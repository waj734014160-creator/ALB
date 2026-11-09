import json
from dataclasses import dataclass
from pathlib import Path
from typing import Dict, Optional, Union

import numpy as np
from scipy.sparse.linalg import spsolve
from skfem import (
    Basis,
    BilinearForm,
    ElementQuad1,
    ElementQuad2,
    ElementTriP1,
    ElementTriP2,
    LinearForm,
    MeshQuad,
    MeshTri,
    asm,
    enforce,
)
from skfem.helpers import dot, grad

from ALB.physics.bearing.decorators import BearingDecoratorBase
from ALB.contracts import (
    BearingInput,
    BearingOutput,
    ConvergenceStatus,
    LifecycleState,
    ResultBundle,
    UnitSystem,
    result_snapshot,
)
from ALB.core.checkpoint import RuntimeCheckpoint, require_checkpoint_token
from ALB.core.diagnostics import sanitize_exception_message
from ALB.core.fem.base import BasePostProcess
from ALB.core.lifecycle import RuntimeLifecycle
from ALB.core.validation import validate_bearing_output
from ALB.config import ThermalConfig
from ALB.config.convergence import validate_thermal_convergence
from ALB.core.numerics.acceleration import IQNILSAccelerator
from .convergence import solve_strategy
from ALB.config.hydraulics_models import normalize_flow_projection
from ALB.core.numerics.damping import AdaptiveDampController
from ALB.physics.film.solver import (
    FilmOutput,
    NodimNewtonFilm,
    RectFilmElem,
    RectFilmNode,
    SkfemNewtonFilm,
    film_args_trans,
)
from ALB.core.numerics.static import calc_fe, calc_fe_vf, calc_ke
from .scales import ThermalNondimScales

_MIU_NUMERIC_FLOOR = 1e-12


def _thermal_linear_diagnostics(matrix, rhs, raw, limited, *, scale=1.0, offset=0.0):
    """Audit the returned temperature against the assembled energy equation.

    Clipping is retained as an iteration safeguard.  A clipped fixed point is
    not necessarily a solution of the energy equation, so report its backward
    residual separately from the linear solver's residual.
    """
    raw = np.asarray(raw, dtype=float)
    limited = np.asarray(limited, dtype=float)
    rhs = np.asarray(rhs, dtype=float)
    lhs = np.asarray(matrix @ limited, dtype=float)
    denominator = max(float(np.max(np.abs(lhs))), float(np.max(np.abs(rhs))), 1e-30)
    residual = float(np.max(np.abs(lhs - rhs)) / denominator)
    raw_lhs = np.asarray(matrix @ raw, dtype=float)
    raw_denominator = max(float(np.max(np.abs(raw_lhs))), float(np.max(np.abs(rhs))), 1e-30)
    return {
        "linear_residual": float(np.max(np.abs(raw_lhs - rhs)) / raw_denominator),
        "energy_residual": residual if np.isfinite(residual) else float("inf"),
        "temperature_clip_count": int(np.count_nonzero(raw != limited)),
        "raw_temperature_min": float(offset + scale * np.min(raw)),
        "raw_temperature_max": float(offset + scale * np.max(raw)),
    }

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------


@dataclass
class ThermalFilmGrid:
    x_axis: np.ndarray
    z_axis: np.ndarray
    x_dim: np.ndarray
    z_dim: np.ndarray
    h_grid: np.ndarray
    ix: np.ndarray
    iz: np.ndarray
    n_film_nodes: int
    film_xs: np.ndarray
    film_zs: np.ndarray

    def __getitem__(self, key):
        return getattr(self, key)


_FILM_MODEL_PARAM_KEYS = [
    "w",
    "x0",
    "lx",
    "lz",
    "nx",
    "nz",
    "miu",
    "c",
    "r",
    "l",
    "ps",
    "rho",
    "dxt",
    "dyt",
    "vf",
]

def _validate_thermal_runtime_config(config: ThermalConfig) -> None:
    """Normalize and validate thermal options required by the solver runtime."""
    config.coupling = str(config.coupling).lower()
    if config.coupling not in {"full", "half"}:
        raise ValueError("coupling must be one of: 'full', 'half'")
    if config.transient_enabled and config.iter_method != "direct":
        raise ValueError(
            "Transient thermal solves currently require iter_method='direct'"
        )


def _transform_film_args(input_args: Dict[str, float]):
    return film_args_trans(*(input_args[key] for key in _FILM_MODEL_PARAM_KEYS))


def _node_sequence(model):
    return list(model.nodes.values())


def _node_coords_array(nodes) -> np.ndarray:
    return np.asarray([node.coords for node in nodes], dtype=float)


def _mesh_doflocs(mesh) -> np.ndarray:
    """Return basis DOF coordinates, including higher-order edge/interior DOFs."""

    return np.asarray(getattr(mesh, "_alb_doflocs", mesh.p), dtype=float)


def _supg_characteristic_length(mesh) -> float:
    """Return the structured-grid length used by the existing SUPG model.

    Explicit pressure/thermal meshes carry their macro-grid dimensions and
    polynomial order.  Computing the nominal nodal spacing from those values
    avoids round-off-sized gaps between coincident Q2 coordinate layers.  The
    legacy mesh path deliberately retains its previous coordinate-based rule.
    """

    doflocs = _mesh_doflocs(mesh)
    if getattr(mesh, "_alb_explicit_mesh", False):
        nx, nz = getattr(mesh, "_alb_macro_shape")
        element_order = int(getattr(mesh, "_alb_element_order"))
        if nx <= 0 or nz <= 0 or element_order <= 0:
            raise ValueError("explicit thermal mesh metadata must be positive")
        dx_mesh = float(np.ptp(doflocs[0])) / (int(nx) * element_order)
        dz_mesh = float(np.ptp(doflocs[1])) / (int(nz) * element_order)
    else:
        tx_unique = np.unique(doflocs[0])
        tz_unique = np.unique(doflocs[1])
        dx_mesh = (
            float(np.min(np.diff(tx_unique))) if tx_unique.size > 1 else 1.0
        )
        dz_mesh = (
            float(np.min(np.diff(tz_unique))) if tz_unique.size > 1 else 1.0
        )
    return float(np.sqrt(dx_mesh**2 + dz_mesh**2))


def _thermal_element(mesh_type: str, element_order: int):
    """Return the pressure-matched thermal finite element."""

    if mesh_type == "triangular":
        return ElementTriP1() if element_order == 1 else ElementTriP2()
    if mesh_type == "quadrilateral":
        return ElementQuad1() if element_order == 1 else ElementQuad2()
    raise ValueError(f"unsupported thermal mesh type: {mesh_type!r}")


def _apply_exact_point_coupling(K, f, basis, point, coefficient, source_value):
    """Apply one conservative point sink/source through FE probe weights."""

    point_array = np.asarray(point, dtype=float).reshape(2, 1)
    if not np.all(np.isfinite(point_array)):
        raise ValueError("supply-hole point coordinates must be finite")
    try:
        weights = basis.probes(point_array).tocsr()
    except ValueError as exc:
        raise ValueError("supply-hole point is outside the thermal mesh") from exc
    if weights.nnz == 0:
        raise ValueError("supply-hole point is outside the thermal mesh")
    if not np.all(np.isfinite(weights.data)):
        raise ValueError("supply-hole thermal projection weights must be finite")
    if not np.isclose(float(weights.sum()), 1.0, rtol=0.0, atol=1.0e-12):
        raise ValueError("supply-hole thermal projection weights must sum to one")
    K = K.tocsr() + float(coefficient) * (weights.T @ weights)
    load = np.asarray(weights.T.toarray(), dtype=float).reshape(-1)
    f = np.asarray(f, dtype=float) + float(coefficient) * float(source_value) * load
    return K, f


def _orifice_source_components(item):
    """Return coordinates, flow, and projection from one thermal source item."""

    if len(item) == 3:
        ox, oz, flow = item
        projection = "nearest_node"
    elif len(item) == 4:
        ox, oz, flow, projection = item
    else:
        raise ValueError("thermal orifice data must contain three or four values")
    values = np.asarray([ox, oz, flow], dtype=float)
    if not np.all(np.isfinite(values)):
        raise ValueError("thermal orifice coordinates and flow must be finite")
    return (
        float(values[0]),
        float(values[1]),
        float(values[2]),
        normalize_flow_projection(projection),
    )


def _build_film_grid(model) -> ThermalFilmGrid:
    nodes = _node_sequence(model)
    coords = _node_coords_array(nodes)
    xs = coords[:, 0]
    zs = coords[:, 1]
    hs = np.fromiter((node.h for node in nodes), dtype=float) * model.args["c"]

    x_axis = np.unique(np.round(xs, 12))
    z_axis = np.unique(np.round(zs, 12))
    x_dim = x_axis * model.args["r"]
    z_dim = z_axis * model.args["l"] / 2.0

    h_grid = np.zeros((x_axis.size, z_axis.size), dtype=float)
    ix = SkfemThermalModel._nearest_index(x_axis, xs)
    iz = SkfemThermalModel._nearest_index(z_axis, zs)
    h_grid[ix, iz] = np.maximum(hs, 1e-9)

    return ThermalFilmGrid(
        x_axis=x_axis,
        z_axis=z_axis,
        x_dim=x_dim,
        z_dim=z_dim,
        h_grid=h_grid,
        ix=ix,
        iz=iz,
        n_film_nodes=len(nodes),
        film_xs=xs,
        film_zs=zs,
    )


def _build_thermal_mesh_data(
    model,
    grid: ThermalFilmGrid,
    *,
    x_axis: np.ndarray,
    z_axis: np.ndarray,
    h_scale: float,
    ps: float,
) -> Dict[str, np.ndarray]:
    """Build shared scikit-fem mesh mappings and pressure gradients.

    The dimensional and nondimensional thermal solvers use the same tensor
    topology.  Only coordinate axes, film-thickness scaling, and pressure scale
    differ, so keeping this block shared prevents the two build_mesh methods
    from drifting apart.
    """
    explicit = model.args.get("mesh_type") is not None
    if explicit:
        pressure_mesh = model.mesh_skfem
        pressure_x = np.asarray(model.args["x_lim"], dtype=float)
        pressure_z = np.asarray(model.args["z_lim"], dtype=float)
        same_coordinates = np.allclose(
            [x_axis[0], x_axis[-1], z_axis[0], z_axis[-1]],
            [pressure_x[0], pressure_x[1], pressure_z[0], pressure_z[1]],
            rtol=0.0,
            atol=1.0e-11,
        )
        if same_coordinates:
            points = pressure_mesh.p.copy()
        else:
            scale_x = (float(x_axis[-1]) - float(x_axis[0])) / (
                pressure_x[1] - pressure_x[0]
            )
            scale_z = (float(z_axis[-1]) - float(z_axis[0])) / (
                pressure_z[1] - pressure_z[0]
            )
            points = np.empty_like(pressure_mesh.p, dtype=float)
            points[0] = (
                pressure_mesh.p[0] - pressure_x[0]
            ) * scale_x + float(x_axis[0])
            points[1] = (
                pressure_mesh.p[1] - pressure_z[0]
            ) * scale_z + float(z_axis[0])
        if model.args["mesh_type"] == "triangular":
            mesh = MeshTri(points, pressure_mesh.t.copy())
        else:
            mesh = MeshQuad(points, pressure_mesh.t.copy())
        basis = Basis(
            mesh,
            _thermal_element(
                str(model.args["mesh_type"]), int(model.args["element_order"])
            ),
            intorder=8,
        )
        doflocs = np.asarray(basis.doflocs, dtype=float)
        mesh._alb_doflocs = doflocs
        mesh._alb_basis = basis
        mesh._alb_explicit_mesh = True
        mesh._alb_macro_shape = (int(model.args["nx"]), int(model.args["nz"]))
        mesh._alb_element_order = int(model.args["element_order"])

        nodes = list(model.nodes.values())
        if len(nodes) != basis.N:
            raise ValueError("pressure and thermal explicit DOF counts must match")
        h_nodal = np.maximum(
            np.asarray([node.h for node in nodes], dtype=float)
            * float(model.args["c"])
            / h_scale,
            1e-9,
        )
        p_nodal = np.asarray([node.p for node in nodes], dtype=float) * ps
        p_field = basis.interpolate(p_nodal)
        dp_dx_nodal = basis.project(p_field.grad[0])
        dp_dz_nodal = basis.project(p_field.grad[1])
        node_ix = SkfemThermalModel._nearest_index(x_axis, doflocs[0])
        node_iz = SkfemThermalModel._nearest_index(z_axis, doflocs[1])
        identity = np.arange(basis.N, dtype=int)
        return {
            "mesh": mesh,
            "basis": basis,
            "h_nodal": h_nodal,
            "grid": grid,
            "ps": ps,
            "dp_dx_nodal": dp_dx_nodal,
            "dp_dz_nodal": dp_dz_nodal,
            "node_ix": node_ix,
            "node_iz": node_iz,
            "film_to_thermal_idx": identity,
            "thermal_to_film_idx": identity.copy(),
            "explicit_mesh": True,
        }

    mesh = MeshTri.init_tensor(x_axis, z_axis)
    basis = Basis(mesh, ElementTriP1())
    mesh._alb_basis = basis

    node_ix = SkfemThermalModel._nearest_index(x_axis, mesh.p[0])
    node_iz = SkfemThermalModel._nearest_index(z_axis, mesh.p[1])
    h_nodal = np.maximum(grid["h_grid"][node_ix, node_iz] / h_scale, 1e-9)

    nodes = list(model.nodes.values())
    p_nodal = np.array([node.p for node in nodes], dtype=float) * ps
    p_grid = np.zeros((x_axis.size, z_axis.size), dtype=float)
    p_grid[grid["ix"], grid["iz"]] = p_nodal

    dp_dx_grid = np.gradient(p_grid, x_axis, axis=0)
    dp_dz_grid = np.gradient(p_grid, z_axis, axis=1)
    dp_dx_nodal = dp_dx_grid[node_ix, node_iz]
    dp_dz_nodal = dp_dz_grid[node_ix, node_iz]

    nx_grid, nz_grid = len(x_axis), len(z_axis)
    grid_to_thermal = np.full((nx_grid, nz_grid), -1, dtype=int)
    grid_to_thermal[node_ix, node_iz] = np.arange(mesh.p.shape[1])
    film_to_thermal_idx = grid_to_thermal[grid["ix"], grid["iz"]]

    grid_to_film = np.full((nx_grid, nz_grid), -1, dtype=int)
    grid_to_film[grid["ix"], grid["iz"]] = np.arange(grid["n_film_nodes"])
    thermal_to_film_idx = grid_to_film[node_ix, node_iz]

    return {
        "mesh": mesh,
        "basis": basis,
        "h_nodal": h_nodal,
        "grid": grid,
        "ps": ps,
        "dp_dx_nodal": dp_dx_nodal,
        "dp_dz_nodal": dp_dz_nodal,
        "node_ix": node_ix,
        "node_iz": node_iz,
        "film_to_thermal_idx": film_to_thermal_idx,
        "thermal_to_film_idx": thermal_to_film_idx,
    }


def wrap_pad_collection_with_thermal(pads, thermal_config: Optional[ThermalConfig]):
    if thermal_config is None:
        return list(pads)

    wrapped_pads = []
    thermal_args = vars(thermal_config).copy()
    for pad in pads:
        cfg = ThermalConfig.from_dict(thermal_args)
        pad_args_nodim = bool(
            getattr(getattr(pad, "main_model", None), "args", {}).get(
                "args_nodim", False
            )
        )
        if pad_args_nodim != bool(cfg.args_nodim):
            raise TypeError(
                "ThermalConfig.args_nodim must match the wrapped pad film model "
                "unit mode."
            )
        wrapper_cls = NodimThermalHydroBearing if pad_args_nodim else ThermalHydroBearing
        wrapped_pads.append(wrapper_cls(pad, cfg))
    return wrapped_pads


# ---------------------------------------------------------------------------
# Viscosity-field aware node and element
# ---------------------------------------------------------------------------


class ViscosityFilmNode(RectFilmNode):
    """Film node extended with a local viscosity ratio field (miu / miu0)."""

    def __init__(self, coords, p=0, h=0, miu_ratio=1.0):
        super().__init__(coords, p=p, h=h)
        self._miu_ratio = miu_ratio

    @property
    def miu_ratio(self):
        return self._miu_ratio

    @miu_ratio.setter
    def miu_ratio(self, val: float):
        self._miu_ratio = val


class ViscosityFilmElem(RectFilmElem):
    """Film element that accounts for per-node viscosity ratio in Reynolds equation.

    With the current reference-viscosity scaling, the nondimensional Reynolds
    equation keeps the Couette/squeeze RHS at lambda0 while the Poiseuille
    diffusion term is divided by the local viscosity ratio miu/miu0. This
    element mirrors that behavior through an effective film thickness

        h_eff_i = h_i / (miu_ratio_i)^(1/3)

    for the stiffness matrix (so that h_eff^3 = h^3 / miu_ratio), while the
    force vector continues to use the reference lambda0.
    """

    def calc_matrixs(self):
        h = np.array([node.h for node in self.nodes.values()])
        miu_r = np.array([node.miu_ratio for node in self.nodes.values()])
        h_eff = h / np.cbrt(np.clip(miu_r, 1e-12, None))
        lr = self.args["lr"]
        self._matrixs["ke"] = calc_ke(h_eff, lr, self.lz, self.lx)

    def calc_rights(self):
        h = np.array([node.h for node in self.nodes.values()])
        lambda0 = float(self.args["lambda0"])
        x0 = self.nodes[0].coords[0]
        vf = self.args["vf"]
        xct = self.args["xct"]
        yct = self.args["yct"]
        # Keep the RHS at the reference scaling; local viscosity only affects
        # the Poiseuille diffusion term above.
        self._rights["fe"] = calc_fe(h, self.lz, lambda0) + calc_fe_vf(
            x0, self.lx, self.lz, lambda0, vf, xct, yct
        )


@BilinearForm
def _reynolds_lhs_miu(u, v, w):
    return w.h3_over_miu * (w.lr**2 * grad(u)[0] * grad(v)[0] + grad(u)[1] * grad(v)[1])


@LinearForm
def _reynolds_rhs_miu0(v, w):
    dh_dx = grad(w.h)[0]
    return (-w.lambda0 * dh_dx - 2.0 * w.lambda0 * w.vf * w.dh_dt) * v


class ViscositySkfemNewtonFilm(SkfemNewtonFilm):
    """Skfem pressure assembly with mu(T) in LHS and mu0 in RHS scaling."""

    def _nodal_pressure_fields(self):
        nodes = [self.node_manager.nodes[i] for i in range(self.node_manager.non)]
        coords = _node_coords_array(nodes)
        h_nodal = np.fromiter((node.h for node in nodes), dtype=float)
        theta = coords[:, 0]
        dh_dt_nodal = self.args["xct"] * np.sin(theta) - self.args["yct"] * np.cos(
            theta
        )
        miu_ratio_nodal = np.fromiter(
            (float(getattr(node, "miu_ratio", 1.0)) for node in nodes), dtype=float
        )
        return h_nodal, dh_dt_nodal, miu_ratio_nodal

    def calc_matrixs_rights(self, calc=True, csc=True):
        if not self._skfem_initialized:
            self._init_skfem()

        if calc:
            h_nodal, dh_dt_nodal, miu_ratio_nodal = self._nodal_pressure_fields()

            h_qp = self.basis.interpolate(h_nodal)
            miu_ratio_qp = self.basis.interpolate(miu_ratio_nodal)
            h3_over_miu_qp = h_qp**3 / np.clip(miu_ratio_qp, 1e-12, None)
            dh_dt_qp = self.basis.interpolate(dh_dt_nodal)

            lambda0 = float(self.args["lambda0"])
            vf = self.args["vf"]
            lr = self.args["lr"]

            K = asm(_reynolds_lhs_miu, self.basis, h3_over_miu=h3_over_miu_qp, lr=lr)
            F = asm(
                _reynolds_rhs_miu0,
                self.basis,
                h=h_qp,
                dh_dt=dh_dt_qp,
                lambda0=lambda0,
                vf=vf,
            )

            if csc:
                self.matrixs = {"ke": K.tocsc()}
            else:
                self.matrixs = {"ke": K.toarray()}
            self.rights = {"fe": F}

        return self.matrixs, self.rights


class NodimViscositySkfemNewtonFilm(NodimNewtonFilm):
    """Nondimensional skfem pressure assembly with mu(T) in the LHS."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        self._skfem_initialized = False
        self.mesh_skfem = None
        self.basis = None

    _init_skfem = SkfemNewtonFilm._init_skfem
    _nodal_pressure_fields = ViscositySkfemNewtonFilm._nodal_pressure_fields
    calc_matrixs_rights = ViscositySkfemNewtonFilm.calc_matrixs_rights


# ---------------------------------------------------------------------------
# Thermal model (scikit-fem based)
# ---------------------------------------------------------------------------


@BilinearForm
def _diffusion_form(u, v, w):
    return w.k * dot(grad(u), grad(v))


@LinearForm
def _source_form(v, w):
    return w.q * v


@BilinearForm
def _advection_diffusion_form(u, v, w):
    """Advection-diffusion bilinear form for the energy equation.

    Weak form of: rho*cv*(qx*dT/dx + qz*dT/dz)
                  = div(k_lub*h*grad(T)) + Phi

    After moving convection to the LHS:
        k_lub*h*dot(grad(u), grad(v)) + rho*cv*(qx*du/dx + qz*du/dz)*v
    """
    diffusion = w.k * dot(grad(u), grad(v))
    convection = w.rho_cv * (w.qx * grad(u)[0] + w.qz * grad(u)[1]) * v
    return diffusion + convection


@BilinearForm
def _supg_stiffness_form(u, v, w):
    """SUPG stabilization bilinear form.

    Adds tau * (q . grad v) * rho_cv * (q . grad u) to the stiffness matrix.
    For linear triangular elements the Laplacian of u vanishes, so only
    the advection operator contributes to the residual.
    """
    q_dot_grad_u = w.qx * grad(u)[0] + w.qz * grad(u)[1]
    q_dot_grad_v = w.qx * grad(v)[0] + w.qz * grad(v)[1]
    return w.tau * w.rho_cv * q_dot_grad_v * q_dot_grad_u


@LinearForm
def _supg_load_form(v, w):
    """SUPG stabilization load form.

    Adds tau * (q . grad v) * Phi to the load vector.
    """
    q_dot_grad_v = w.qx * grad(v)[0] + w.qz * grad(v)[1]
    return w.tau * q_dot_grad_v * w.q


@BilinearForm
def _transient_mass_form(u, v, w):
    return w.rho_cv_h_over_dt * u * v


@LinearForm
def _transient_rhs_form(v, w):
    return w.rho_cv_h_over_dt * w.t_prev * v


@BilinearForm
def _temperature_flux_source_jacobian_form(u, v, w):
    t_grad = grad(w.t_current)
    flux_term = w.rho_cv * (
        w.dqx_dt * u * t_grad[0] + w.dqz_dt * u * t_grad[1]
    ) * v
    source_term = w.dphi_dt * u * v
    return flux_term - source_term


@BilinearForm
def _nondim_temperature_flux_source_jacobian_form(u, v, w):
    t_grad = grad(w.t_current)
    flux_term = (w.dqx_dt * u * t_grad[0] + w.dqz_dt * u * t_grad[1]) * v
    source_term = w.dphi_dt * u * v
    return flux_term - source_term


class SkfemThermalModel:
    """Steady thermal model in the x-z plane solved by scikit-fem.

    This dimensional implementation is retained as a reference for direct
    dimensional thermal solves and validation.  Public thermal-bearing wrappers
    use :class:`SkfemThermalModelNondim` as the coupled solve core.
    """

    def __init__(self, config: ThermalConfig):
        _validate_thermal_runtime_config(config)
        self.config = config

    @staticmethod
    def _nearest_index(sorted_axis: np.ndarray, values: np.ndarray) -> np.ndarray:
        idx = np.searchsorted(sorted_axis, values)
        idx = np.clip(idx, 0, len(sorted_axis) - 1)
        left = np.clip(idx - 1, 0, len(sorted_axis) - 1)
        use_left = np.abs(values - sorted_axis[left]) < np.abs(
            values - sorted_axis[idx]
        )
        return np.where(use_left, left, idx)

    def _extract_rect_grid(self, model) -> ThermalFilmGrid:
        return _build_film_grid(model)

    def build_mesh(self, model, grid: Optional[ThermalFilmGrid] = None):
        """Build the thermal mesh and geometry data from the film model.

        Returns a dict with mesh, basis, interpolation arrays, pressure
        gradients, and the film-grid info needed later by ``solve``.
        Call once per geometry change (not every viscosity update).
        """
        if grid is None:
            grid = self._extract_rect_grid(model)
        x_dim = grid["x_dim"]
        z_dim = grid["z_dim"]

        omega = model.args["w"] * 2.0 * np.pi / 60.0
        surface_speed = omega * model.args["r"]

        rho = float(model.args["rho"])
        c_m = float(model.args["c"])
        l_m = float(model.args["l"])

        ps = float(model.args["ps"])
        mesh_data = _build_thermal_mesh_data(
            model, grid, x_axis=x_dim, z_axis=z_dim, h_scale=1.0, ps=ps
        )
        mesh_data.update(
            {
                "surface_speed": surface_speed,
                "rho": rho,
                "c_m": c_m,
                "l_m": l_m,
            }
        )
        return mesh_data

    def update_pressure_gradients(self, model, mesh_data: dict):
        """Update only the pressure gradients in mesh_data (no mesh rebuild)."""
        grid = mesh_data["grid"]
        ps = mesh_data["ps"]
        if mesh_data.get("explicit_mesh", False):
            basis = mesh_data["basis"]
            p_nodal = np.asarray(
                [node.p for node in model.nodes.values()], dtype=float
            ) * ps
            pressure = basis.interpolate(p_nodal)
            mesh_data["dp_dx_nodal"] = basis.project(pressure.grad[0])
            mesh_data["dp_dz_nodal"] = basis.project(pressure.grad[1])
            return
        x_dim = grid["x_dim"]
        z_dim = grid["z_dim"]

        nodes = list(model.nodes.values())
        p_nodal = np.array([n.p for n in nodes], dtype=float) * ps
        p_grid = np.zeros((len(x_dim), len(z_dim)), dtype=float)
        p_grid[grid["ix"], grid["iz"]] = p_nodal

        dp_dx_grid = np.gradient(p_grid, x_dim, axis=0)
        dp_dz_grid = np.gradient(p_grid, z_dim, axis=1)

        node_ix = mesh_data["node_ix"]
        node_iz = mesh_data["node_iz"]
        mesh_data["dp_dx_nodal"] = dp_dx_grid[node_ix, node_iz]
        mesh_data["dp_dz_nodal"] = dp_dz_grid[node_ix, node_iz]

    def _prepare_viscosity_nodal(self, viscosity, mesh) -> np.ndarray:
        viscosity_input = np.asarray(viscosity, dtype=float)
        if viscosity_input.size == 1:
            viscosity_nodal = np.full(
                _mesh_doflocs(mesh).shape[1], float(viscosity_input), dtype=float
            )
        elif viscosity_input.size == _mesh_doflocs(mesh).shape[1]:
            viscosity_nodal = viscosity_input.reshape(-1).copy()
        else:
            viscosity_nodal = np.full(
                _mesh_doflocs(mesh).shape[1], float(np.mean(viscosity_input)), dtype=float
            )
        return np.clip(viscosity_nodal, self.config.miu_min, self.config.miu_max)

    def _calc_flux_and_source(self, mesh_data: dict, viscosity_nodal: np.ndarray):
        h_nodal = mesh_data["h_nodal"]
        surface_speed = mesh_data["surface_speed"]
        dp_dx = mesh_data["dp_dx_nodal"]
        dp_dz = mesh_data["dp_dz_nodal"]

        viscosity_safe = np.maximum(viscosity_nodal, _MIU_NUMERIC_FLOOR)
        h3_over_12mu = h_nodal**3 / (12.0 * viscosity_safe)
        qx_nodal = surface_speed * h_nodal / 2.0 - h3_over_12mu * dp_dx
        qz_nodal = -h3_over_12mu * dp_dz

        phi_couette = viscosity_nodal * surface_speed**2 / h_nodal
        phi_poiseuille = h3_over_12mu * (dp_dx**2 + dp_dz**2)
        phi_nodal = self.config.heat_partition * (phi_couette + phi_poiseuille)
        return qx_nodal, qz_nodal, phi_nodal

    def _orifice_flow_totals(self, orifice_data: Optional[list]):
        if not orifice_data:
            return 0.0, 0.0
        return sum(abs(item[2]) for item in orifice_data), sum(
            item[2] for item in orifice_data
        )

    def _orifice_flow_diagnostics(self, model, orifice_data: Optional[list]):
        """Return dimensional and nondimensional totals for dimensional sources."""
        total_vol, net_vol = self._orifice_flow_totals(orifice_data)
        args = model.args
        input_args = getattr(model, "_input_args", {})
        miu0 = float(
            self.config.miu0
            if self.config.miu0 is not None
            else args.get("miu0", input_args.get("miu", args.get("miu")))
        )
        lr = float(args["lr"])
        qw = float(args["ps"]) * float(args["c"]) ** 3 / (12.0 * miu0 * lr)
        return {
            "q_orifice_total": total_vol,
            "q_orifice_net": net_vol,
            "q_orifice_total_vol": total_vol,
            "q_orifice_net_vol": net_vol,
            "q_orifice_total_nondim": total_vol / qw if qw else 0.0,
            "q_orifice_net_nondim": net_vol / qw if qw else 0.0,
        }

    def _conductivity_2d_nodal(self, h_nodal: np.ndarray) -> np.ndarray:
        """Return depth-integrated conductivity ``k_lub * h`` in W/K."""
        return float(self.config.k_lub) * np.asarray(h_nodal, dtype=float)

    def _assemble_energy_system(
        self, basis, rho_cv, h_nodal, qx_nodal, qz_nodal, phi_nodal
    ):
        k_2d = self._conductivity_2d_nodal(h_nodal)
        K = asm(
            _advection_diffusion_form,
            basis,
            k=basis.interpolate(k_2d),
            rho_cv=rho_cv,
            qx=basis.interpolate(qx_nodal),
            qz=basis.interpolate(qz_nodal),
        )
        f = asm(_source_form, basis, q=basis.interpolate(phi_nodal))
        return K, f

    def _apply_transient_term(self, K, f, basis, h_nodal, rho_cv, temperature_prev):
        dt = self.config.dt
        if dt is None or dt <= 0:
            raise ValueError("Transient thermal solve requires a positive dt")
        if temperature_prev is None:
            raise ValueError(
                "Transient thermal solve requires temperature_prev as the initial field"
            )
        t_prev = np.asarray(temperature_prev, dtype=float).reshape(-1)
        if t_prev.size != basis.N:
            raise ValueError(
                "temperature_prev size must match the thermal mesh node count"
            )
        rho_cv_h_over_dt = rho_cv * h_nodal / dt
        interp_mass = basis.interpolate(rho_cv_h_over_dt)
        interp_t_prev = basis.interpolate(t_prev)
        K += asm(_transient_mass_form, basis, rho_cv_h_over_dt=interp_mass)
        f += asm(
            _transient_rhs_form,
            basis,
            rho_cv_h_over_dt=interp_mass,
            t_prev=interp_t_prev,
        )
        return K, f

    def _apply_supg(
        self,
        K,
        f,
        mesh,
        basis,
        rho_cv,
        h_nodal,
        qx_nodal,
        qz_nodal,
        phi_nodal,
    ):
        if not self.config.supg:
            return K, f
        q_mag = np.sqrt(qx_nodal**2 + qz_nodal**2)
        h_elem = _supg_characteristic_length(mesh)
        alpha_diff = self._conductivity_2d_nodal(h_nodal) / (rho_cv + 1e-30)
        pe_h = q_mag * h_elem / (2.0 * alpha_diff + 1e-30)
        pe_safe = np.clip(pe_h, 1e-10, 500.0)
        xi = 1.0 / np.tanh(pe_safe) - 1.0 / pe_safe
        tau_nodal = xi * h_elem / (2.0 * q_mag + 1e-12)
        interp_qx = basis.interpolate(qx_nodal)
        interp_qz = basis.interpolate(qz_nodal)
        interp_tau = basis.interpolate(tau_nodal)
        interp_phi = basis.interpolate(phi_nodal)
        K += asm(
            _supg_stiffness_form,
            basis,
            rho_cv=rho_cv,
            qx=interp_qx,
            qz=interp_qz,
            tau=interp_tau,
        )
        f += asm(
            _supg_load_form,
            basis,
            qx=interp_qx,
            qz=interp_qz,
            tau=interp_tau,
            q=interp_phi,
        )
        return K, f

    def _boundary_nodes(self, mesh, qz_nodal):
        doflocs = _mesh_doflocs(mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        x_min, x_max = float(tx.min()), float(tx.max())
        z_min, z_max = float(tz.min()), float(tz.max())
        tol_x = (x_max - x_min) * 1e-8
        tol_z = (z_max - z_min) * 1e-8

        inlet_nodes = np.where(np.abs(tx - x_min) < tol_x)[0]
        side_z_min = np.where(np.abs(tz - z_min) < tol_z)[0]
        side_z_max = np.where(np.abs(tz - z_max) < tol_z)[0]

        side_mode = str(self.config.axial_side_bc).lower()
        dirichlet_parts = [inlet_nodes]
        if side_mode == "fixed":
            dirichlet_parts.extend([side_z_min, side_z_max])
        elif side_mode == "adiabatic":
            pass
        elif side_mode == "inflow_fixed":
            if side_z_min.size > 0 and float(np.mean(qz_nodal[side_z_min])) > 0.0:
                dirichlet_parts.append(side_z_min)
            if side_z_max.size > 0 and float(np.mean(qz_nodal[side_z_max])) < 0.0:
                dirichlet_parts.append(side_z_max)
        else:
            raise ValueError(
                "axial_side_bc must be one of: 'fixed', 'adiabatic', 'inflow_fixed'"
            )
        return inlet_nodes, np.unique(np.concatenate(dirichlet_parts)).astype(int)

    def _apply_orifice_sources(self, K, f, mesh, rho_cv, t_supply, orifice_data):
        if not orifice_data:
            return K, f
        doflocs = _mesh_doflocs(mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        sources = [_orifice_source_components(item) for item in orifice_data]
        for ox, oz, q_vol, projection in sources:
            if q_vol > 0 and projection == "element_shape":
                K, f = _apply_exact_point_coupling(
                    K,
                    f,
                    mesh._alb_basis,
                    (ox, oz),
                    rho_cv * q_vol,
                    t_supply,
                )
        nearest_matrix = None
        for ox, oz, q_vol, projection in sources:
            if q_vol <= 0 or projection != "nearest_node":
                continue
            if nearest_matrix is None:
                nearest_matrix = K.tolil()
            dist2 = (tx - ox) ** 2 + (tz - oz) ** 2
            j = int(np.argmin(dist2))
            alpha_o = rho_cv * q_vol
            nearest_matrix[j, j] += alpha_o
            f[j] += alpha_o * t_supply
        if nearest_matrix is not None:
            K = nearest_matrix.tocsr()
        return K, f

    def _temperature_boundary_values(self, size, inlet_nodes, t_supply):
        side_temp = (
            self.config.axial_side_t
            if self.config.axial_side_t is not None
            else t_supply
        )
        t_bc = np.full(size, side_temp, dtype=float)
        t_bc[inlet_nodes] = t_supply
        return t_bc

    def _calc_flux_source_derivatives(
        self,
        mesh_data: dict,
        viscosity_nodal: np.ndarray,
        dviscosity_dt: np.ndarray,
    ):
        h_nodal = mesh_data["h_nodal"]
        surface_speed = mesh_data["surface_speed"]
        dp_dx = mesh_data["dp_dx_nodal"]
        dp_dz = mesh_data["dp_dz_nodal"]

        viscosity_safe = np.maximum(viscosity_nodal, _MIU_NUMERIC_FLOOR)
        h3_over_12mu = h_nodal**3 / (12.0 * viscosity_safe)
        dh3_over_12mu_dt = (
            -(h_nodal**3) / (12.0 * viscosity_safe**2) * dviscosity_dt
        )
        qx_nodal = surface_speed * h_nodal / 2.0 - h3_over_12mu * dp_dx
        qz_nodal = -h3_over_12mu * dp_dz
        dqx_dt = -dh3_over_12mu_dt * dp_dx
        dqz_dt = -dh3_over_12mu_dt * dp_dz

        pressure_grad_sq = dp_dx**2 + dp_dz**2
        phi_couette = viscosity_nodal * surface_speed**2 / h_nodal
        phi_poiseuille = h3_over_12mu * pressure_grad_sq
        dphi_dt = self.config.heat_partition * (
            dviscosity_dt * surface_speed**2 / h_nodal
            + dh3_over_12mu_dt * pressure_grad_sq
        )
        phi_nodal = self.config.heat_partition * (phi_couette + phi_poiseuille)
        return qx_nodal, qz_nodal, phi_nodal, dqx_dt, dqz_dt, dphi_dt

    def _viscosity_from_temperature_with_derivative(
        self,
        temperature: np.ndarray,
        *,
        miu0: float,
        t_ref: float,
    ):
        raw = float(miu0) * np.exp(-self.config.beta * (temperature - float(t_ref)))
        viscosity = np.clip(raw, self.config.miu_min, self.config.miu_max)
        active = (raw > self.config.miu_min) & (raw < self.config.miu_max)
        dviscosity_dt = np.where(active, -self.config.beta * viscosity, 0.0)
        return viscosity, dviscosity_dt

    def _calc_supg_tau_nodal(
        self, mesh, rho_cv, h_nodal, qx_nodal, qz_nodal
    ):
        q_mag = np.sqrt(qx_nodal**2 + qz_nodal**2)
        h_elem = _supg_characteristic_length(mesh)
        alpha_diff = self._conductivity_2d_nodal(h_nodal) / (rho_cv + 1e-30)
        pe_h = q_mag * h_elem / (2.0 * alpha_diff + 1e-30)
        pe_safe = np.clip(pe_h, 1e-10, 500.0)
        xi = 1.0 / np.tanh(pe_safe) - 1.0 / pe_safe
        return xi * h_elem / (2.0 * q_mag + 1e-12)

    @staticmethod
    def _apply_dirichlet_to_residual_jacobian(K, f, J_extra, temperature, nodes, t_bc):
        J = (K + J_extra).tolil()
        residual = np.asarray(K @ temperature - f, dtype=float)
        if nodes.size > 0:
            residual[nodes] = temperature[nodes] - t_bc[nodes]
            for node in nodes:
                J.rows[int(node)] = [int(node)]
                J.data[int(node)] = [1.0]
        return residual, J.tocsr()

    @staticmethod
    def _apply_dirichlet_to_residual(K, f, temperature, nodes, t_bc):
        """Apply Dirichlet rows to a residual without building a Jacobian."""
        residual = np.asarray(K @ temperature - f, dtype=float)
        if nodes.size > 0:
            residual[nodes] = temperature[nodes] - t_bc[nodes]
        return residual

    @staticmethod
    def _relative_residual_norm(residual, K, temperature, f, free_nodes):
        if free_nodes.size == 0:
            selected = residual
        else:
            selected = residual[free_nodes]
        numerator = float(np.max(np.abs(selected))) if selected.size else 0.0
        scale_vec = np.asarray(K @ temperature, dtype=float)
        denominator = max(
            float(np.max(np.abs(scale_vec))) if scale_vec.size else 0.0,
            float(np.max(np.abs(f))) if f.size else 0.0,
            1.0,
        )
        return numerator / denominator

    def _initial_temperature_guess(
        self,
        basis,
        t_supply: float,
        temperature_initial: Optional[np.ndarray],
        lower: float,
        upper: float,
    ):
        if temperature_initial is None:
            return np.full(basis.N, t_supply, dtype=float)
        guess = np.asarray(temperature_initial, dtype=float).reshape(-1)
        if guess.size != basis.N:
            return np.full(basis.N, t_supply, dtype=float)
        return np.clip(guess.copy(), lower, upper)

    def _assemble_supg_with_frozen_tau(
        self,
        K,
        f,
        basis,
        qx_nodal,
        qz_nodal,
        phi_nodal,
        *,
        rho_cv: Optional[float] = None,
        tau_nodal: Optional[np.ndarray] = None,
        nondim: bool = False,
    ):
        if not self.config.supg:
            return K, f
        if tau_nodal is None:
            raise ValueError("tau_nodal is required for frozen SUPG assembly")
        form_k = _nondim_supg_stiffness_form if nondim else _supg_stiffness_form
        kwargs = {
            "qx": basis.interpolate(qx_nodal),
            "qz": basis.interpolate(qz_nodal),
            "tau": basis.interpolate(tau_nodal),
        }
        if not nondim:
            kwargs["rho_cv"] = rho_cv
        K += asm(form_k, basis, **kwargs)
        form_f = _nondim_supg_load_form if nondim else _supg_load_form
        f += asm(
            form_f,
            basis,
            qx=basis.interpolate(qx_nodal),
            qz=basis.interpolate(qz_nodal),
            tau=basis.interpolate(tau_nodal),
            q=basis.interpolate(phi_nodal),
        )
        return K, f

    def solve_segregated_newton(
        self,
        model,
        viscosity: Union[float, np.ndarray],
        mesh_data: Optional[dict] = None,
        orifice_data: Optional[list] = None,
        temperature_prev: Optional[np.ndarray] = None,
        transient: bool = False,
        *,
        temperature_initial: Optional[np.ndarray] = None,
        miu0: Optional[float] = None,
        t_ref: Optional[float] = None,
    ) -> Dict[str, np.ndarray]:
        """Solve the fixed-pressure nonlinear thermal equation by Newton iteration."""
        if mesh_data is None:
            mesh_data = self.build_mesh(model)

        mesh = mesh_data["mesh"]
        basis = mesh_data["basis"]
        grid = mesh_data["grid"]
        t_supply = (
            self.config.t_supply
            if self.config.t_supply is not None
            else self.config.t_in
        )
        orifice_diagnostics = self._orifice_flow_diagnostics(model, orifice_data)
        rho_cv = mesh_data["rho"] * self.config.cp_lub
        miu0_value = float(
            miu0
            if miu0 is not None
            else self.config.miu0
            if self.config.miu0 is not None
            else np.mean(np.asarray(viscosity, dtype=float))
        )
        t_ref_value = float(
            t_ref
            if t_ref is not None
            else self.config.t_ref
            if self.config.t_ref is not None
            else self.config.t_in
        )
        lower = t_supply - 5.0
        upper = t_supply + self.config.max_delta_t
        temperature = self._initial_temperature_guess(
            basis, t_supply, temperature_initial, lower, upper
        )

        initial_miu, initial_dmiu = self._viscosity_from_temperature_with_derivative(
            temperature, miu0=miu0_value, t_ref=t_ref_value
        )
        initial_qx, initial_qz, _, _, _, _ = self._calc_flux_source_derivatives(
            mesh_data, initial_miu, initial_dmiu
        )
        tau_nodal = (
            self._calc_supg_tau_nodal(
                mesh, rho_cv, mesh_data["h_nodal"], initial_qx, initial_qz
            )
            if self.config.supg
            else None
        )
        inlet_nodes, dirichlet_nodes = self._boundary_nodes(mesh, initial_qz)
        t_bc = self._temperature_boundary_values(basis.N, inlet_nodes, t_supply)
        if dirichlet_nodes.size > 0:
            temperature[dirichlet_nodes] = t_bc[dirichlet_nodes]
        all_nodes = np.arange(basis.N, dtype=int)
        free_nodes = np.setdiff1d(all_nodes, dirichlet_nodes, assume_unique=False)

        def residual_system(current, *, include_jacobian: bool):
            viscosity_nodal, dviscosity_dt = (
                self._viscosity_from_temperature_with_derivative(
                    current, miu0=miu0_value, t_ref=t_ref_value
                )
            )
            qx_nodal, qz_nodal, phi_nodal, dqx_dt, dqz_dt, dphi_dt = (
                self._calc_flux_source_derivatives(
                    mesh_data, viscosity_nodal, dviscosity_dt
                )
            )
            K, f = self._assemble_energy_system(
                basis,
                rho_cv,
                mesh_data["h_nodal"],
                qx_nodal,
                qz_nodal,
                phi_nodal,
            )
            if transient:
                K, f = self._apply_transient_term(
                    K, f, basis, mesh_data["h_nodal"], rho_cv, temperature_prev
                )
            K, f = self._assemble_supg_with_frozen_tau(
                K,
                f,
                basis,
                qx_nodal,
                qz_nodal,
                phi_nodal,
                rho_cv=rho_cv,
                tau_nodal=tau_nodal,
                nondim=False,
            )
            K, f = self._apply_orifice_sources(
                K, f, mesh, rho_cv, t_supply, orifice_data
            )
            if include_jacobian:
                J_extra = asm(
                    _temperature_flux_source_jacobian_form,
                    basis,
                    rho_cv=rho_cv,
                    dqx_dt=basis.interpolate(dqx_dt),
                    dqz_dt=basis.interpolate(dqz_dt),
                    dphi_dt=basis.interpolate(dphi_dt),
                    t_current=basis.interpolate(current),
                )
                residual, J = self._apply_dirichlet_to_residual_jacobian(
                    K, f, J_extra, current, dirichlet_nodes, t_bc
                )
            else:
                residual = self._apply_dirichlet_to_residual(
                    K, f, current, dirichlet_nodes, t_bc
                )
                J = None
            norm = self._relative_residual_norm(
                residual, K, current, f, free_nodes
            )
            return residual, J, norm, K, f, viscosity_nodal, qx_nodal, qz_nodal, phi_nodal

        tol = (
            self.config.thermal_newton_tol
            if self.config.thermal_newton_tol is not None
            else self.config.tol
        )
        converged = False
        iterations = 0
        line_search_steps = 0
        residual_norm = np.inf
        final_fields = None
        for i in range(self.config.thermal_newton_max_iter):
            iterations = i + 1
            (
                residual,
                J,
                residual_norm,
                K,
                f,
                viscosity_nodal,
                qx_nodal,
                qz_nodal,
                phi_nodal,
            ) = residual_system(temperature, include_jacobian=True)
            final_fields = (viscosity_nodal, qx_nodal, qz_nodal, phi_nodal)
            if residual_norm < tol:
                converged = True
                break
            delta = spsolve(J, -residual)
            if not np.all(np.isfinite(delta)):
                break
            alpha = float(self.config.thermal_newton_damp)
            accepted = False
            trial = temperature
            trial_norm = residual_norm
            if self.config.thermal_newton_line_search:
                while alpha >= self.config.thermal_newton_min_damp:
                    candidate = np.clip(temperature + alpha * delta, lower, upper)
                    if dirichlet_nodes.size > 0:
                        candidate[dirichlet_nodes] = t_bc[dirichlet_nodes]
                    _, _, candidate_norm, *_ = residual_system(
                        candidate, include_jacobian=False
                    )
                    if np.isfinite(candidate_norm) and candidate_norm < residual_norm:
                        trial = candidate
                        trial_norm = candidate_norm
                        accepted = True
                        break
                    alpha *= 0.5
                    line_search_steps += 1
                if not accepted:
                    break
            else:
                alpha = max(alpha, self.config.thermal_newton_min_damp)
                trial = np.clip(temperature + alpha * delta, lower, upper)
                if dirichlet_nodes.size > 0:
                    trial[dirichlet_nodes] = t_bc[dirichlet_nodes]
                _, _, trial_norm, *_ = residual_system(
                    trial, include_jacobian=False
                )
                if not np.isfinite(trial_norm):
                    break
            temperature = trial
            residual_norm = trial_norm
        else:
            (
                _,
                _,
                residual_norm,
                _,
                _,
                viscosity_nodal,
                qx_nodal,
                qz_nodal,
                phi_nodal,
            ) = residual_system(temperature, include_jacobian=False)
            final_fields = (viscosity_nodal, qx_nodal, qz_nodal, phi_nodal)

        if final_fields is None:
            viscosity_nodal, _ = self._viscosity_from_temperature_with_derivative(
                temperature, miu0=miu0_value, t_ref=t_ref_value
            )
            qx_nodal, qz_nodal, phi_nodal = self._calc_flux_and_source(
                mesh_data, viscosity_nodal
            )
        else:
            viscosity_nodal, qx_nodal, qz_nodal, phi_nodal = final_fields

        return {
            "temperature": temperature,
            "t_eff": float(np.mean(temperature)),
            "mesh": mesh,
            "n_film_nodes": grid["n_film_nodes"],
            "grid": grid,
            **orifice_diagnostics,
            "newton_converged": bool(converged),
            "newton_iterations": int(iterations),
            "newton_residual": float(residual_norm),
            "newton_line_search_steps": int(line_search_steps),
            "viscosity_nodal": viscosity_nodal,
            "qx": qx_nodal,
            "qz": qz_nodal,
            "heat_source": phi_nodal,
        }

    def solve(
        self,
        model,
        viscosity: Union[float, np.ndarray],
        mesh_data: Optional[dict] = None,
        orifice_data: Optional[list] = None,
        temperature_prev: Optional[np.ndarray] = None,
        transient: bool = False,
    ) -> Dict[str, np.ndarray]:
        """Solve the 2-D advection-diffusion energy equation on the film.

        Governing equation (with constant c_v):

            rho * c_v * (qx * dT/dx + qz * dT/dz)
                = div(k_lub*h*grad(T)) + mu*U^2/h
                  + h^3/(12*mu) * [(dp/dx)^2 + (dp/dz)^2]

        where the in-plane volume fluxes are:

            qx = U*h/2 - h^3/(12*mu) * dp/dx
            qz =       - h^3/(12*mu) * dp/dz
        """
        if mesh_data is None:
            mesh_data = self.build_mesh(model)

        mesh = mesh_data["mesh"]
        basis = mesh_data["basis"]
        grid = mesh_data["grid"]
        viscosity_nodal = self._prepare_viscosity_nodal(viscosity, mesh)
        qx_nodal, qz_nodal, phi_nodal = self._calc_flux_and_source(
            mesh_data, viscosity_nodal
        )
        t_supply = (
            self.config.t_supply
            if self.config.t_supply is not None
            else self.config.t_in
        )
        orifice_diagnostics = self._orifice_flow_diagnostics(model, orifice_data)

        rho_cv = mesh_data["rho"] * self.config.cp_lub
        K, f = self._assemble_energy_system(
            basis,
            rho_cv,
            mesh_data["h_nodal"],
            qx_nodal,
            qz_nodal,
            phi_nodal,
        )

        if transient:
            K, f = self._apply_transient_term(
                K, f, basis, mesh_data["h_nodal"], rho_cv, temperature_prev
            )

        K, f = self._apply_supg(
            K,
            f,
            mesh,
            basis,
            rho_cv,
            mesh_data["h_nodal"],
            qx_nodal,
            qz_nodal,
            phi_nodal,
        )
        inlet_nodes, dirichlet_nodes = self._boundary_nodes(mesh, qz_nodal)
        K, f = self._apply_orifice_sources(K, f, mesh, rho_cv, t_supply, orifice_data)
        t_bc = self._temperature_boundary_values(K.shape[0], inlet_nodes, t_supply)

        if dirichlet_nodes.size > 0:
            K_bc, f_bc = enforce(K, f, D=dirichlet_nodes, x=t_bc)
        else:
            K_bc, f_bc = K, f
        t_raw = spsolve(K_bc, f_bc)

        # Clamp to physical range
        t_nodal = np.clip(t_raw, t_supply - 5.0, t_supply + self.config.max_delta_t)

        return {
            **_thermal_linear_diagnostics(K_bc, f_bc, t_raw, t_nodal),
            "temperature": t_nodal,
            "t_eff": float(np.mean(t_nodal)),
            "mesh": mesh,
            "n_film_nodes": grid["n_film_nodes"],
            "grid": grid,
            **orifice_diagnostics,
        }


@BilinearForm
def _nondim_advection_diffusion_form(u, v, w):
    diffusion = w.diff_x * grad(u)[0] * grad(v)[0] + w.diff_z * grad(u)[1] * grad(v)[1]
    convection = (w.qx * grad(u)[0] + w.qz * grad(u)[1]) * v
    return diffusion + convection


@BilinearForm
def _nondim_supg_stiffness_form(u, v, w):
    q_dot_grad_u = w.qx * grad(u)[0] + w.qz * grad(u)[1]
    q_dot_grad_v = w.qx * grad(v)[0] + w.qz * grad(v)[1]
    return w.tau * q_dot_grad_v * q_dot_grad_u


@LinearForm
def _nondim_supg_load_form(v, w):
    q_dot_grad_v = w.qx * grad(v)[0] + w.qz * grad(v)[1]
    return w.tau * q_dot_grad_v * w.q


class SkfemThermalModelNondim(SkfemThermalModel):
    """Thermal model assembled in nondimensional coordinates and fields.

    The maintained ``solve`` path supports steady and implicit-Euler transient
    systems. The compatibility-only segregated quasi-Newton path remains steady
    and is planned for removal in a later release.
    """

    @staticmethod
    def _apply_nondim_orifice_sources(
        K,
        f,
        mesh,
        t_supply_nondim: float,
        orifice_data: Optional[list],
    ):
        """Apply explicit nondimensional point-source flow to the thermal system."""
        if not orifice_data:
            return K, f
        doflocs = _mesh_doflocs(mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        sources = [_orifice_source_components(item) for item in orifice_data]
        for ox, oz, q_nondim, projection in sources:
            if q_nondim > 0.0 and projection == "element_shape":
                K, f = _apply_exact_point_coupling(
                    K,
                    f,
                    mesh._alb_basis,
                    (ox, oz),
                    q_nondim,
                    t_supply_nondim,
                )
        nearest_matrix = None
        for ox, oz, q_nondim, projection in sources:
            if q_nondim <= 0.0 or projection != "nearest_node":
                continue
            if nearest_matrix is None:
                nearest_matrix = K.tolil()
            dist2 = (tx - ox) ** 2 + (tz - oz) ** 2
            node_index = int(np.argmin(dist2))
            nearest_matrix[node_index, node_index] += float(q_nondim)
            f[node_index] += float(q_nondim) * float(t_supply_nondim)
        if nearest_matrix is not None:
            K = nearest_matrix.tocsr()
        return K, f

    def build_mesh(self, model, grid: Optional[ThermalFilmGrid] = None):
        if grid is None:
            grid = self._extract_rect_grid(model)
        x_axis = grid["x_axis"]
        z_axis = grid["z_axis"]

        scales = ThermalNondimScales.from_model_config(
            model,
            self.config,
            miu0=float(model.args["miu0"]),
        )
        mesh_data = _build_thermal_mesh_data(
            model, grid, x_axis=x_axis, z_axis=z_axis, h_scale=model.args["c"], ps=1.0
        )
        mesh_data["scales"] = scales
        mesh_data["ps"] = scales.ps
        return mesh_data

    def _nondim_viscosity_from_temperature_with_derivative(
        self, temperature_bar: np.ndarray, scales: ThermalNondimScales
    ):
        raw_dim = scales.viscosity_from_temperature_nondim(temperature_bar)
        clipped_dim = np.clip(raw_dim, self.config.miu_min, self.config.miu_max)
        active = (raw_dim > self.config.miu_min) & (raw_dim < self.config.miu_max)
        miu_bar = np.clip(scales.viscosity_to_nondim(clipped_dim), 1e-12, None)
        dmiu_bar_dt = np.where(active, -scales.beta_nondim * miu_bar, 0.0)
        return clipped_dim, miu_bar, dmiu_bar_dt

    @staticmethod
    def _calc_nondim_flux_source_derivatives(
        mesh_data: dict,
        miu_bar: np.ndarray,
        dmiu_bar_dt: np.ndarray,
    ):
        h_bar = mesh_data["h_nodal"]
        scales: ThermalNondimScales = mesh_data["scales"]
        dp_dx_bar = mesh_data["dp_dx_nodal"]
        dp_dz_bar = mesh_data["dp_dz_nodal"]

        ax_coeff = scales.lr**2 * h_bar**3 / miu_bar
        az_coeff = scales.lr * h_bar**3 / miu_bar
        dax_dt = -(scales.lr**2 * h_bar**3) / (miu_bar**2) * dmiu_bar_dt
        daz_dt = -(scales.lr * h_bar**3) / (miu_bar**2) * dmiu_bar_dt

        qx_bar = scales.lambda0 * h_bar - ax_coeff * dp_dx_bar
        qz_bar = -az_coeff * dp_dz_bar
        conv_x = qx_bar
        conv_z = qz_bar / scales.lr
        dconv_x_dt = -dax_dt * dp_dx_bar
        dconv_z_dt = (-daz_dt * dp_dz_bar) / scales.lr

        shear_coeff = scales.lambda0**2 / (3.0 * scales.lr**2)
        grad_sq = scales.lr**2 * dp_dx_bar**2 + dp_dz_bar**2
        phi_bar = scales.theta_e * (
            shear_coeff * miu_bar / h_bar + h_bar**3 / miu_bar * grad_sq
        )
        dphi_dt = scales.theta_e * (
            shear_coeff * dmiu_bar_dt / h_bar
            - h_bar**3 / (miu_bar**2) * grad_sq * dmiu_bar_dt
        )
        return conv_x, conv_z, phi_bar, dconv_x_dt, dconv_z_dt, dphi_dt

    @staticmethod
    def _nondim_orifice_flow_diagnostics(
        orifice_data: Optional[list], scales: ThermalNondimScales
    ) -> Dict[str, float]:
        """Return diagnostics while the point-source input stays nondimensional."""
        if orifice_data:
            total_nondim = float(sum(abs(item[2]) for item in orifice_data))
            net_nondim = float(sum(item[2] for item in orifice_data))
        else:
            total_nondim = 0.0
            net_nondim = 0.0
        total_vol = total_nondim * scales.qw
        net_vol = net_nondim * scales.qw
        return {
            "q_orifice_total": total_vol,
            "q_orifice_net": net_vol,
            "q_orifice_total_vol": total_vol,
            "q_orifice_net_vol": net_vol,
            "q_orifice_total_nondim": total_nondim,
            "q_orifice_net_nondim": net_nondim,
        }

    def _nondim_diffusion_coefficients(
        self, h_bar: np.ndarray, scales: ThermalNondimScales
    ):
        """Return local nondimensional diffusion coefficients for ``k_lub*h``."""
        rho_cv = scales.rho * scales.cp
        k_2d = self._conductivity_2d_nodal(scales.c * np.asarray(h_bar, dtype=float))
        diff_x = k_2d / (rho_cv * scales.qf * scales.r + 1e-30)
        return diff_x, diff_x / (scales.lr**2)

    def _calc_nondim_supg_tau_nodal(self, mesh, diff_x, diff_z, conv_x, conv_z):
        q_mag = np.sqrt(conv_x**2 + conv_z**2)
        h_elem = _supg_characteristic_length(mesh)
        alpha_nd = np.maximum(np.maximum(diff_x, diff_z), 1e-30)
        pe_h = q_mag * h_elem / (2.0 * alpha_nd + 1e-30)
        pe_safe = np.clip(pe_h, 1e-10, 500.0)
        xi = 1.0 / np.tanh(pe_safe) - 1.0 / pe_safe
        return xi * h_elem / (2.0 * q_mag + 1e-12)

    def update_pressure_gradients(self, model, mesh_data: dict):
        grid = mesh_data["grid"]
        if mesh_data.get("explicit_mesh", False):
            basis = mesh_data["basis"]
            p_nodal = np.asarray(
                [node.p for node in model.nodes.values()], dtype=float
            )
            pressure = basis.interpolate(p_nodal)
            mesh_data["dp_dx_nodal"] = basis.project(pressure.grad[0])
            mesh_data["dp_dz_nodal"] = basis.project(pressure.grad[1])
            return
        x_axis = grid["x_axis"]
        z_axis = grid["z_axis"]

        nodes = list(model.nodes.values())
        p_nodal = np.array([node.p for node in nodes], dtype=float)
        p_grid = np.zeros((len(x_axis), len(z_axis)), dtype=float)
        p_grid[grid["ix"], grid["iz"]] = p_nodal

        dp_dx_grid = np.gradient(p_grid, x_axis, axis=0)
        dp_dz_grid = np.gradient(p_grid, z_axis, axis=1)

        node_ix = mesh_data["node_ix"]
        node_iz = mesh_data["node_iz"]
        mesh_data["dp_dx_nodal"] = dp_dx_grid[node_ix, node_iz]
        mesh_data["dp_dz_nodal"] = dp_dz_grid[node_ix, node_iz]

    def _apply_nondim_transient_term(
        self,
        K,
        f,
        basis,
        h_bar: np.ndarray,
        scales: ThermalNondimScales,
        temperature_prev: np.ndarray,
        t_supply: float,
    ):
        """Add the dimensionless film thermal storage term."""
        dt = self.config.dt
        if dt is None or dt <= 0:
            raise ValueError("Transient thermal solve requires a positive dt")
        if temperature_prev is None:
            raise ValueError(
                "Transient thermal solve requires temperature_prev as the initial field"
            )
        t_prev = np.asarray(temperature_prev, dtype=float).reshape(-1)
        if t_prev.size != basis.N:
            raise ValueError(
                "temperature_prev size must match the thermal mesh node count"
            )
        t_prev_bar = scales.temperature_to_nondim(t_prev, t_supply)
        storage_over_dt = h_bar * scales.c * scales.r / (scales.qf * dt)
        interp_mass = basis.interpolate(storage_over_dt)
        interp_t_prev = basis.interpolate(t_prev_bar)
        K += asm(_transient_mass_form, basis, rho_cv_h_over_dt=interp_mass)
        f += asm(
            _transient_rhs_form,
            basis,
            rho_cv_h_over_dt=interp_mass,
            t_prev=interp_t_prev,
        )
        return K, f

    def solve_segregated_newton(
        self,
        model,
        viscosity: Union[float, np.ndarray],
        mesh_data: Optional[dict] = None,
        orifice_data: Optional[list] = None,
        temperature_prev: Optional[np.ndarray] = None,
        transient: bool = False,
        *,
        temperature_initial: Optional[np.ndarray] = None,
        miu0: Optional[float] = None,
        t_ref: Optional[float] = None,
    ) -> Dict[str, np.ndarray]:
        """Solve the compatibility-only steady thermal quasi-Newton system.

        This path is less stable than the maintained direct iteration and is
        planned for removal in a later release. It remains callable for existing
        configurations without a runtime deprecation warning, but it must not gain
        new capabilities such as transient storage.
        """
        if transient:
            raise NotImplementedError(
                "The compatibility-only nondimensional segregated Newton thermal "
                "subsolver supports steady solves only; use iter_method='direct' "
                "for transient solves."
            )
        if mesh_data is None:
            mesh_data = self.build_mesh(model)

        mesh = mesh_data["mesh"]
        basis = mesh_data["basis"]
        scales: ThermalNondimScales = mesh_data["scales"]
        t_supply = (
            self.config.t_supply
            if self.config.t_supply is not None
            else self.config.t_in
        )
        lower = -5.0 / scales.delta_t
        upper = self.config.max_delta_t / scales.delta_t
        if temperature_initial is None:
            temperature_bar = np.zeros(basis.N, dtype=float)
        else:
            initial = np.asarray(temperature_initial, dtype=float).reshape(-1)
            if initial.size == basis.N:
                temperature_bar = scales.temperature_to_nondim(initial, t_supply)
            else:
                temperature_bar = np.zeros(basis.N, dtype=float)
        temperature_bar = np.clip(temperature_bar, lower, upper)

        orifice_diagnostics = self._nondim_orifice_flow_diagnostics(
            orifice_data, scales
        )
        diff_x, diff_z = self._nondim_diffusion_coefficients(
            mesh_data["h_nodal"], scales
        )

        _, initial_miu_bar, initial_dmiu = (
            self._nondim_viscosity_from_temperature_with_derivative(
                temperature_bar, scales
            )
        )
        initial_qx, initial_qz, _, _, _, _ = (
            self._calc_nondim_flux_source_derivatives(
                mesh_data, initial_miu_bar, initial_dmiu
            )
        )
        tau_nodal = (
            self._calc_nondim_supg_tau_nodal(
                mesh, diff_x, diff_z, initial_qx, initial_qz
            )
            if self.config.supg
            else None
        )

        t_supply_dim = (
            self.config.t_supply
            if self.config.t_supply is not None
            else self.config.t_in
        )
        side_temp = (
            self.config.axial_side_t
            if self.config.axial_side_t is not None
            else t_supply_dim
        )
        side_temp_bar = scales.temperature_to_nondim(side_temp, t_supply_dim)
        doflocs = _mesh_doflocs(mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        x_min, x_max = float(tx.min()), float(tx.max())
        z_min, z_max = float(tz.min()), float(tz.max())
        tol_x = (x_max - x_min) * 1e-8
        tol_z = (z_max - z_min) * 1e-8
        inlet_nodes = np.where(np.abs(tx - x_min) < tol_x)[0]
        side_z_min = np.where(np.abs(tz - z_min) < tol_z)[0]
        side_z_max = np.where(np.abs(tz - z_max) < tol_z)[0]
        side_mode = str(self.config.axial_side_bc).lower()
        dirichlet_parts = [inlet_nodes]
        if side_mode == "fixed":
            dirichlet_parts.extend([side_z_min, side_z_max])
        elif side_mode == "adiabatic":
            pass
        elif side_mode == "inflow_fixed":
            if side_z_min.size > 0 and float(np.mean(initial_qz[side_z_min])) > 0.0:
                dirichlet_parts.append(side_z_min)
            if side_z_max.size > 0 and float(np.mean(initial_qz[side_z_max])) < 0.0:
                dirichlet_parts.append(side_z_max)
        else:
            raise ValueError(
                "axial_side_bc must be one of: 'fixed', 'adiabatic', 'inflow_fixed'"
            )
        dirichlet_nodes = np.unique(np.concatenate(dirichlet_parts)).astype(int)
        t_bc = np.full(basis.N, side_temp_bar, dtype=float)
        t_bc[inlet_nodes] = 0.0
        if dirichlet_nodes.size > 0:
            temperature_bar[dirichlet_nodes] = t_bc[dirichlet_nodes]
        all_nodes = np.arange(basis.N, dtype=int)
        free_nodes = np.setdiff1d(all_nodes, dirichlet_nodes, assume_unique=False)

        def residual_system(current_bar, *, include_jacobian: bool):
            miu_nodal, miu_bar, dmiu_bar_dt = (
                self._nondim_viscosity_from_temperature_with_derivative(
                    current_bar, scales
                )
            )
            conv_x, conv_z, phi_bar, dconv_x_dt, dconv_z_dt, dphi_dt = (
                self._calc_nondim_flux_source_derivatives(
                    mesh_data, miu_bar, dmiu_bar_dt
                )
            )
            K = asm(
                _nondim_advection_diffusion_form,
                basis,
                diff_x=basis.interpolate(diff_x),
                diff_z=basis.interpolate(diff_z),
                qx=basis.interpolate(conv_x),
                qz=basis.interpolate(conv_z),
            )
            f = asm(_source_form, basis, q=basis.interpolate(phi_bar))
            K, f = self._assemble_supg_with_frozen_tau(
                K,
                f,
                basis,
                conv_x,
                conv_z,
                phi_bar,
                tau_nodal=tau_nodal,
                nondim=True,
            )
            K, f = self._apply_nondim_orifice_sources(
                K, f, mesh, 0.0, orifice_data
            )
            if include_jacobian:
                J_extra = asm(
                    _nondim_temperature_flux_source_jacobian_form,
                    basis,
                    dqx_dt=basis.interpolate(dconv_x_dt),
                    dqz_dt=basis.interpolate(dconv_z_dt),
                    dphi_dt=basis.interpolate(dphi_dt),
                    t_current=basis.interpolate(current_bar),
                )
                residual, J = self._apply_dirichlet_to_residual_jacobian(
                    K, f, J_extra, current_bar, dirichlet_nodes, t_bc
                )
            else:
                residual = self._apply_dirichlet_to_residual(
                    K, f, current_bar, dirichlet_nodes, t_bc
                )
                J = None
            norm = self._relative_residual_norm(
                residual, K, current_bar, f, free_nodes
            )
            return residual, J, norm, K, f, miu_nodal, conv_x, conv_z, phi_bar

        tol = (
            self.config.thermal_newton_tol
            if self.config.thermal_newton_tol is not None
            else self.config.tol
        )
        converged = False
        iterations = 0
        line_search_steps = 0
        residual_norm = np.inf
        final_fields = None
        for i in range(self.config.thermal_newton_max_iter):
            iterations = i + 1
            (
                residual,
                J,
                residual_norm,
                K,
                f,
                miu_nodal,
                conv_x,
                conv_z,
                phi_bar,
            ) = residual_system(temperature_bar, include_jacobian=True)
            final_fields = (miu_nodal, conv_x, conv_z, phi_bar)
            if residual_norm < tol:
                converged = True
                break
            delta = spsolve(J, -residual)
            if not np.all(np.isfinite(delta)):
                break
            alpha = float(self.config.thermal_newton_damp)
            accepted = False
            trial = temperature_bar
            trial_norm = residual_norm
            if self.config.thermal_newton_line_search:
                while alpha >= self.config.thermal_newton_min_damp:
                    candidate = np.clip(temperature_bar + alpha * delta, lower, upper)
                    if dirichlet_nodes.size > 0:
                        candidate[dirichlet_nodes] = t_bc[dirichlet_nodes]
                    _, _, candidate_norm, *_ = residual_system(
                        candidate, include_jacobian=False
                    )
                    if np.isfinite(candidate_norm) and candidate_norm < residual_norm:
                        trial = candidate
                        trial_norm = candidate_norm
                        accepted = True
                        break
                    alpha *= 0.5
                    line_search_steps += 1
                if not accepted:
                    break
            else:
                alpha = max(alpha, self.config.thermal_newton_min_damp)
                trial = np.clip(temperature_bar + alpha * delta, lower, upper)
                if dirichlet_nodes.size > 0:
                    trial[dirichlet_nodes] = t_bc[dirichlet_nodes]
                _, _, trial_norm, *_ = residual_system(
                    trial, include_jacobian=False
                )
                if not np.isfinite(trial_norm):
                    break
            temperature_bar = trial
            residual_norm = trial_norm
        else:
            (
                _,
                _,
                residual_norm,
                _,
                _,
                miu_nodal,
                conv_x,
                conv_z,
                phi_bar,
            ) = residual_system(temperature_bar, include_jacobian=False)
            final_fields = (miu_nodal, conv_x, conv_z, phi_bar)

        if final_fields is None:
            miu_nodal, miu_bar, _ = (
                self._nondim_viscosity_from_temperature_with_derivative(
                    temperature_bar, scales
                )
            )
            conv_x, conv_z, phi_bar, _, _, _ = (
                self._calc_nondim_flux_source_derivatives(
                    mesh_data, miu_bar, np.zeros_like(miu_bar)
                )
            )
        else:
            miu_nodal, conv_x, conv_z, phi_bar = final_fields
        t_nodal = scales.temperature_from_nondim(temperature_bar, t_supply)
        qz_bar = conv_z * scales.lr

        return {
            "temperature": t_nodal,
            "temperature_nondim": temperature_bar,
            "t_eff": float(np.mean(t_nodal)),
            "t_eff_nondim": float(np.mean(temperature_bar)),
            "mesh": mesh,
            "n_film_nodes": mesh_data["grid"]["n_film_nodes"],
            "grid": mesh_data["grid"],
            **orifice_diagnostics,
            "qx_nondim": conv_x,
            "qz_nondim": qz_bar,
            "heat_source_nondim": phi_bar,
            "scales": scales,
            "newton_converged": bool(converged),
            "newton_iterations": int(iterations),
            "newton_residual": float(residual_norm),
            "newton_line_search_steps": int(line_search_steps),
            "viscosity_nodal": miu_nodal,
        }

    def solve(
        self,
        model,
        viscosity: Union[float, np.ndarray],
        mesh_data: Optional[dict] = None,
        orifice_data: Optional[list] = None,
        temperature_prev: Optional[np.ndarray] = None,
        transient: bool = False,
    ) -> Dict[str, np.ndarray]:
        if mesh_data is None:
            mesh_data = self.build_mesh(model)

        mesh = mesh_data["mesh"]
        basis = mesh_data["basis"]
        h_bar = mesh_data["h_nodal"]
        scales: ThermalNondimScales = mesh_data["scales"]
        dp_dx_bar = mesh_data["dp_dx_nodal"]
        dp_dz_bar = mesh_data["dp_dz_nodal"]

        viscosity_input = np.asarray(viscosity, dtype=float)
        if viscosity_input.size == 1:
            miu_nodal = np.full(
                _mesh_doflocs(mesh).shape[1],
                float(viscosity_input),
                dtype=float,
            )
        elif viscosity_input.size == _mesh_doflocs(mesh).shape[1]:
            miu_nodal = viscosity_input.reshape(-1).copy()
        else:
            miu_nodal = np.full(
                _mesh_doflocs(mesh).shape[1],
                float(np.mean(viscosity_input)),
                dtype=float,
            )
        miu_nodal = np.clip(miu_nodal, self.config.miu_min, self.config.miu_max)
        miu_bar = np.clip(scales.viscosity_to_nondim(miu_nodal), 1e-12, None)

        qx_bar = scales.lambda0 * h_bar - scales.lr**2 * h_bar**3 / miu_bar * dp_dx_bar
        qz_bar = -scales.lr * h_bar**3 / miu_bar * dp_dz_bar
        conv_x = qx_bar
        conv_z = qz_bar / scales.lr

        phi_bar = scales.theta_e * (
            scales.lambda0**2 / (3.0 * scales.lr**2) * miu_bar / h_bar
            + h_bar**3 / miu_bar * (scales.lr**2 * dp_dx_bar**2 + dp_dz_bar**2)
        )

        orifice_diagnostics = self._nondim_orifice_flow_diagnostics(
            orifice_data, scales
        )
        diff_x, diff_z = self._nondim_diffusion_coefficients(h_bar, scales)
        K = asm(
            _nondim_advection_diffusion_form,
            basis,
            diff_x=basis.interpolate(diff_x),
            diff_z=basis.interpolate(diff_z),
            qx=basis.interpolate(conv_x),
            qz=basis.interpolate(conv_z),
        )
        f = asm(_source_form, basis, q=basis.interpolate(phi_bar))

        if self.config.supg:
            q_mag = np.sqrt(conv_x**2 + conv_z**2)
            h_elem = _supg_characteristic_length(mesh)
            alpha_nd = np.maximum(np.maximum(diff_x, diff_z), 1e-30)
            pe_h = q_mag * h_elem / (2.0 * alpha_nd + 1e-30)
            pe_safe = np.clip(pe_h, 1e-10, 500.0)
            xi = 1.0 / np.tanh(pe_safe) - 1.0 / pe_safe
            tau_nodal = xi * h_elem / (2.0 * q_mag + 1e-12)
            K += asm(
                _nondim_supg_stiffness_form,
                basis,
                qx=basis.interpolate(conv_x),
                qz=basis.interpolate(conv_z),
                tau=basis.interpolate(tau_nodal),
            )
            f += asm(
                _nondim_supg_load_form,
                basis,
                qx=basis.interpolate(conv_x),
                qz=basis.interpolate(conv_z),
                tau=basis.interpolate(tau_nodal),
                q=basis.interpolate(phi_bar),
            )

        t_supply = (
            self.config.t_supply
            if self.config.t_supply is not None
            else self.config.t_in
        )
        if transient:
            K, f = self._apply_nondim_transient_term(
                K, f, basis, h_bar, scales, temperature_prev, t_supply
            )

        K, f = self._apply_nondim_orifice_sources(
            K, f, mesh, 0.0, orifice_data
        )

        side_temp = (
            self.config.axial_side_t
            if self.config.axial_side_t is not None
            else t_supply
        )
        side_temp_bar = scales.temperature_to_nondim(side_temp, t_supply)

        doflocs = _mesh_doflocs(mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        x_min, x_max = float(tx.min()), float(tx.max())
        z_min, z_max = float(tz.min()), float(tz.max())
        tol_x = (x_max - x_min) * 1e-8
        tol_z = (z_max - z_min) * 1e-8

        inlet_nodes = np.where(np.abs(tx - x_min) < tol_x)[0]
        side_z_min = np.where(np.abs(tz - z_min) < tol_z)[0]
        side_z_max = np.where(np.abs(tz - z_max) < tol_z)[0]

        side_mode = str(self.config.axial_side_bc).lower()
        dirichlet_parts = [inlet_nodes]
        if side_mode == "fixed":
            dirichlet_parts.extend([side_z_min, side_z_max])
        elif side_mode == "adiabatic":
            pass
        elif side_mode == "inflow_fixed":
            if side_z_min.size > 0 and float(np.mean(conv_z[side_z_min])) > 0.0:
                dirichlet_parts.append(side_z_min)
            if side_z_max.size > 0 and float(np.mean(conv_z[side_z_max])) < 0.0:
                dirichlet_parts.append(side_z_max)
        else:
            raise ValueError(
                "axial_side_bc must be one of: 'fixed', 'adiabatic', 'inflow_fixed'"
            )
        dirichlet_nodes = np.unique(np.concatenate(dirichlet_parts)).astype(int)

        t_bc = np.full(K.shape[0], side_temp_bar, dtype=float)
        t_bc[inlet_nodes] = 0.0
        if dirichlet_nodes.size > 0:
            K_bc, f_bc = enforce(K, f, D=dirichlet_nodes, x=t_bc)
        else:
            K_bc, f_bc = K, f
        t_bar_raw = spsolve(K_bc, f_bc)
        t_bar = np.clip(
            t_bar_raw, -5.0 / scales.delta_t, self.config.max_delta_t / scales.delta_t
        )
        t_nodal = scales.temperature_from_nondim(t_bar, t_supply)

        return {
            **_thermal_linear_diagnostics(
                K_bc, f_bc, t_bar_raw, t_bar, scale=scales.delta_t, offset=t_supply
            ),
            "temperature": t_nodal,
            "temperature_nondim": t_bar,
            "t_eff": float(np.mean(t_nodal)),
            "t_eff_nondim": float(np.mean(t_bar)),
            "mesh": mesh,
            "n_film_nodes": mesh_data["grid"]["n_film_nodes"],
            "grid": mesh_data["grid"],
            **orifice_diagnostics,
            "qx_nondim": qx_bar,
            "qz_nondim": qz_bar,
            "heat_source_nondim": phi_bar,
            "scales": scales,
        }


class ThermalPostProcess(BasePostProcess):
    """Post-processing utilities for thermo-hydrodynamic results.

    The post-process data is stored on the structured film grid so pressure,
    temperature and viscosity fields can be rendered with quadrilateral cells.
    """

    _FIELD_MAP = {
        "pressure": "pressure_field",
        "temperature": "temperature_field",
        "viscosity": "viscosity_field_grid",
    }

    def __init__(self, bearing):
        super().__init__()
        self.bearing = bearing

    def update(self, result: Dict[str, object]) -> Dict[str, object]:
        required = [
            "field_x",
            "field_z",
            "pressure_field",
            "temperature_field",
            "viscosity_field_grid",
        ]
        missing = [key for key in required if key not in result]
        if missing:
            raise KeyError(
                "Thermal post-process requires structured fields in result: "
                + ", ".join(missing)
            )

        x_axis = np.asarray(result["field_x"], dtype=float).copy()
        z_axis = np.asarray(result["field_z"], dtype=float).copy()
        x_grid, z_grid = np.meshgrid(x_axis, z_axis, indexing="ij")

        data = {
            "x_axis": x_axis,
            "z_axis": z_axis,
            "x_grid": x_grid,
            "z_grid": z_grid,
            "pressure_field": np.asarray(result["pressure_field"], dtype=float).copy(),
            "temperature_field": np.asarray(
                result["temperature_field"], dtype=float
            ).copy(),
            "viscosity_field_grid": np.asarray(
                result["viscosity_field_grid"], dtype=float
            ).copy(),
            "mesh_type": "quadrilateral",
            "summary": {
                "t_eff": float(result.get("t_eff", np.nan)),
                "viscosity_mean": float(result.get("viscosity", np.nan)),
                "thermal_converged": bool(result.get("thermal_converged", False)),
                "thermal_iterations": int(result.get("thermal_iterations", 0)),
                "thermal_transient": bool(result.get("thermal_transient", False)),
            },
        }
        self.postprocess_result = data
        return data

    def _require_data(self) -> Dict[str, object]:
        if not self.postprocess_result:
            raise RuntimeError(
                "No thermal post-process data available. Run ThermalHydroBearing.output() first."
            )
        return self.postprocess_result

    def _field_key(self, field: str) -> str:
        field_key = self._FIELD_MAP.get(str(field).lower())
        if field_key is None:
            raise ValueError("field must be one of: pressure, temperature, viscosity")
        return field_key

    @property
    def pressure_field(self) -> np.ndarray:
        return self._require_data()["pressure_field"]

    @property
    def temperature_field(self) -> np.ndarray:
        return self._require_data()["temperature_field"]

    @property
    def viscosity_field(self) -> np.ndarray:
        return self._require_data()["viscosity_field_grid"]

    @property
    def x_axis(self) -> np.ndarray:
        return self._require_data()["x_axis"]

    @property
    def z_axis(self) -> np.ndarray:
        return self._require_data()["z_axis"]

    def to_dict(self) -> Dict[str, object]:
        data = self._require_data()
        return {
            key: value.copy()
            if isinstance(value, np.ndarray)
            else dict(value)
            if isinstance(value, dict)
            else value
            for key, value in data.items()
        }

    def save(self, path: Union[str, Path]) -> Path:
        data = self._require_data()
        output_path = Path(path)
        output_path.mkdir(parents=True, exist_ok=True)

        np.savetxt(output_path / "x_axis.csv", data["x_axis"], delimiter=",")
        np.savetxt(output_path / "z_axis.csv", data["z_axis"], delimiter=",")
        np.savetxt(
            output_path / "pressure_field.csv", data["pressure_field"], delimiter=","
        )
        np.savetxt(
            output_path / "temperature_field.csv",
            data["temperature_field"],
            delimiter=",",
        )
        np.savetxt(
            output_path / "viscosity_field.csv",
            data["viscosity_field_grid"],
            delimiter=",",
        )
        np.savez(
            output_path / "thermal_fields.npz",
            x_axis=data["x_axis"],
            z_axis=data["z_axis"],
            pressure_field=data["pressure_field"],
            temperature_field=data["temperature_field"],
            viscosity_field=data["viscosity_field_grid"],
        )
        (output_path / "summary.json").write_text(
            json.dumps(data["summary"], indent=2), encoding="utf-8"
        )
        return output_path

    def _plot_quad_field(
        self,
        field: str,
        *,
        title: str,
        colorbar_label: str,
        cmap: str,
        ax=None,
        show: bool = True,
        save_path: Optional[Union[str, Path]] = None,
    ):
        import matplotlib.pyplot as plt

        data = self._require_data()
        field_key = self._field_key(field)
        if ax is None:
            fig, ax = plt.subplots(figsize=(7, 4.5))
        else:
            fig = ax.figure

        quad = ax.pcolormesh(
            data["x_grid"],
            data["z_grid"],
            data[field_key],
            shading="auto",
            cmap=cmap,
        )
        fig.colorbar(quad, ax=ax, label=colorbar_label)
        ax.set_xlabel("x [m]")
        ax.set_ylabel("z [m]")
        ax.set_title(title)

        if save_path is not None:
            fig.savefig(save_path, dpi=160, bbox_inches="tight")
        if show:
            plt.show()
        return fig, ax

    def plot_pressure_field(self, ax=None, show: bool = True, save_path=None):
        return self._plot_quad_field(
            "pressure",
            title="Pressure Field",
            colorbar_label="Pa",
            cmap="viridis",
            ax=ax,
            show=show,
            save_path=save_path,
        )

    def plot_temperature_field(self, ax=None, show: bool = True, save_path=None):
        return self._plot_quad_field(
            "temperature",
            title="Temperature Field",
            colorbar_label="degC",
            cmap="inferno",
            ax=ax,
            show=show,
            save_path=save_path,
        )

    def plot_viscosity_field(self, ax=None, show: bool = True, save_path=None):
        return self._plot_quad_field(
            "viscosity",
            title="Viscosity Field",
            colorbar_label="Pa.s",
            cmap="coolwarm",
            ax=ax,
            show=show,
            save_path=save_path,
        )

    def plot_line(
        self,
        field: str,
        *,
        axis: str = "x",
        index: Optional[int] = None,
        coordinate: Optional[float] = None,
        ax=None,
        show: bool = True,
        save_path: Optional[Union[str, Path]] = None,
    ):
        import matplotlib.pyplot as plt

        data = self._require_data()
        field_key = self._field_key(field)
        axis = str(axis).lower()
        field_values = np.asarray(data[field_key], dtype=float)

        if ax is None:
            fig, ax = plt.subplots(figsize=(7, 4.5))
        else:
            fig = ax.figure

        if axis == "x":
            fixed_axis = data["z_axis"]
            sweep_axis = data["x_axis"]
            if coordinate is not None:
                index = int(np.argmin(np.abs(fixed_axis - coordinate)))
            if index is None:
                index = fixed_axis.size // 2
            curve = field_values[:, index]
            subtitle = f"z={fixed_axis[index]:.4e} m"
            ax.set_xlabel("x [m]")
        elif axis == "z":
            fixed_axis = data["x_axis"]
            sweep_axis = data["z_axis"]
            if coordinate is not None:
                index = int(np.argmin(np.abs(fixed_axis - coordinate)))
            if index is None:
                index = fixed_axis.size // 2
            curve = field_values[index, :]
            subtitle = f"x={fixed_axis[index]:.4e} m"
            ax.set_xlabel("z [m]")
        else:
            raise ValueError("axis must be 'x' or 'z'")

        ax.plot(sweep_axis, curve, linewidth=1.5)
        ax.set_ylabel(field.capitalize())
        ax.set_title(f"{field.capitalize()} Line ({subtitle})")
        ax.grid(True, alpha=0.3)

        if save_path is not None:
            fig.savefig(save_path, dpi=160, bbox_inches="tight")
        if show:
            plt.show()
        return fig, ax


# ---------------------------------------------------------------------------
# Thermal-hydro bearing wrapper (viscosity field propagation)
# ---------------------------------------------------------------------------


class NodimThermalHydroBearing(BearingDecoratorBase):
    """Thermal-hydro bearing wrapper consuming nondimensional inputs/outputs.

    This is the *base* (nondimensional) implementation of the thermal-pressure
    coupled wrapper, mirroring the design of :class:`NodimFilmModel` ->
    :class:`FilmModel`: the base class only accepts nondimensional inputs and
    runs the nondimensional pressure / thermal solvers.  Conversion of
    dimensional inputs is delegated entirely to :class:`ThermalHydroBearing`,
    which performs the dim->nondim translation at the ``__init__`` boundary
    and then delegates to this base class.

    Replaces the original mean-viscosity approach.  The film model nodes are
    replaced with ``ViscosityFilmNode`` and elements with
    ``ViscosityFilmElem`` so that the Reynolds-equation FE matrices account
    for the spatially varying viscosity.
    """

    # The thermal state (temperature, viscosity field, transient memory) is
    # not a side-effect-free function of the rotor state. Opt out explicitly
    # so __getattr__ does not forward the inner isothermal probe_force.
    probe_force = None

    unit_system = "nondimensional"
    input_dto_type = BearingInput

    def __init__(self, bearing, thermal_config: Optional[ThermalConfig] = None):
        if not all(
            callable(getattr(bearing, name, None))
            for name in ("_reset_for_owner", "_prepare_raw", "_solve_raw")
        ):
            raise TypeError(
                "thermal bearing requires a native mixed-bearing runtime"
            )
        super().__init__(bearing)
        cfg = (
            thermal_config
            if thermal_config is not None
            else ThermalConfig(args_nodim=True)
        )
        _validate_thermal_runtime_config(cfg)
        self._validate_inputs(bearing, cfg)
        self.config = cfg
        self._convergence_profile = validate_thermal_convergence(
            cfg.convergence, heat_partition_steps=cfg.heat_partition_steps,
            iter_method=cfg.iter_method,
        )
        self._strategy_last_field = None
        self._strategy_eccentricity_warned = False

        model = self.bearing.main_model
        input_args = getattr(model, "_input_args", {})
        attached_miu0 = input_args.get(
            "miu", model.args.get("miu0", model.args.get("miu"))
        )
        miu0 = float(1.0 if attached_miu0 is None else attached_miu0)
        if (
            cfg.args_nodim
            and cfg.miu0 is not None
            and attached_miu0 is not None
            and not np.isclose(float(cfg.miu0), miu0, rtol=1e-12, atol=1e-15)
        ):
            raise ValueError(
                "ThermalConfig.miu0 conflicts with the physical reference viscosity "
                "attached to the nondimensional film model"
            )
        self._miu0 = miu0 if self.config.miu0 is None else float(self.config.miu0)
        self._t_ref = (
            self.config.t_in if self.config.t_ref is None else float(self.config.t_ref)
        )

        self._ensure_pressure_backend()
        self._freeze_reference_lambda()
        self._freeze_reference_viscosity()

        # Replace nodes and elements with viscosity-aware versions.
        self._replace_nodes_and_elems()
        self._thermal_grid = _build_film_grid(self.bearing.main_model)

        self.thermal_model = self._build_thermal_model()
        self._last_thermal: Dict[str, object] = {}
        self.post_process = ThermalPostProcess(self)
        self._temperature_prev: Optional[np.ndarray] = None
        self._lifecycle = RuntimeLifecycle(
            type(self).__name__,
            input_label="bearing input",
        )
        self._pending_input: BearingInput | None = None
        self._latest_output: BearingOutput | None = None
        self._latest_result: ResultBundle | None = None
        self._failure: ResultBundle | None = None
        self._convergence_status = ConvergenceStatus.pending(
            "runtime is not initialized"
        )
        self._reset_for_owner()

    @property
    def lifecycle_state(self) -> LifecycleState:
        """Return the native thermal-bearing lifecycle state."""

        return self._lifecycle.state

    @property
    def convergence_status(self) -> ConvergenceStatus:
        """Return cached coupled pressure/thermal convergence."""

        return self._convergence_status

    # ------------------------------------------------------------------
    # Hooks for dimensional subclass override
    # ------------------------------------------------------------------

    def _validate_inputs(self, bearing, cfg: ThermalConfig) -> None:
        """Reject dimensional inputs.  Overridden by :class:`ThermalHydroBearing`."""
        if not cfg.args_nodim:
            raise TypeError(
                "NodimThermalHydroBearing requires a nondimensional ThermalConfig "
                "(args_nodim=True). Use ThermalHydroBearing for dimensional "
                "inputs."
            )
        film_args = getattr(bearing.main_model, "args", {})
        if not film_args.get("args_nodim", False):
            raise TypeError(
                "NodimThermalHydroBearing requires the wrapped bearing to use a "
                "nondimensional film model (main_model.args['args_nodim']=True). "
                "Use ThermalHydroBearing for dimensional film models."
            )

    def _build_thermal_model(self):
        """Return the thermal solver instance.  Overridden by dim subclass."""
        return SkfemThermalModelNondim(self.config)

    def __getattr__(self, name):
        if name == "init":
            raise AttributeError(
                "bearing runtimes are ready after construction"
            )
        bearing = self.__dict__.get("bearing")
        if bearing is None:
            raise AttributeError(name)
        return getattr(bearing, name)

    def _ensure_pressure_backend(self):
        """Replace the bearing's film model with the nondim viscosity-aware variant."""
        old_model = self.bearing.main_model
        if isinstance(old_model, NodimViscositySkfemNewtonFilm):
            return

        save_switch = getattr(old_model, "save_switch", {"p": False, "h": False})
        x_lim = old_model.args["x_lim"]
        z_lim = old_model.args["z_lim"]
        new_model = NodimViscositySkfemNewtonFilm(
            lambda_value=old_model.args["lambda"],
            lambda0=old_model.args.get("lambda0", old_model.args["lambda"]),
            lr=old_model.args["lr"],
            x0=x_lim[0],
            lx=x_lim[1] - x_lim[0],
            lz=z_lim[1] - z_lim[0],
            nx=old_model.args["nx"],
            nz=old_model.args["nz"],
            miu=self._miu0,
            c=old_model.args.get("c", 1.0),
            r=old_model.args.get("r", 1.0),
            l=old_model.args.get("l", 2.0 * old_model.args["lr"]),
            ps=old_model.args.get("ps", 1.0),
            rho=old_model.args.get("rho", 1.0),
            w=old_model.args.get("w"),
            dxt=old_model.args.get("dxt", 0.0),
            dyt=old_model.args.get("dyt", 0.0),
            vf=old_model.args.get("vf", 1.0),
            xct=old_model.args.get("xct", 0.0),
            yct=old_model.args.get("yct", 0.0),
            angle_unit="rad",
            input_args=getattr(old_model, "_input_args", {}),
            mesh_type=old_model.args.get("mesh_type"),
            element_order=old_model.args.get("element_order"),
            triangle_diagonal=old_model.args.get("triangle_diagonal", "default"),
            reynold=old_model.args.get("reynold", True),
            error_set=getattr(old_model, "_error_set", 1e-7),
            damp=getattr(old_model, "_damp", 0.8),
            adaptive_damp=getattr(old_model, "_adaptive_damp_config", None),
            save_p=save_switch.get("p", False),
            save_h=save_switch.get("h", False),
            mesh=old_model.mesh,
            filmboundary=old_model.boundary,
            node_manager=old_model.node_manager,
            elem_manager=old_model.elem_manager,
            matrix_process=old_model.matrix_process,
        )
        new_model._results = [
            np.array(r, dtype=float).copy() for r in old_model.results
        ]

        self.bearing.main_model = new_model
        if hasattr(self.bearing, "_output"):
            self.bearing._output = FilmOutput(new_model)

    def _current_film_input_args(self, model) -> Dict[str, float]:
        input_args = dict(getattr(model, "_input_args", {}))
        hub = getattr(self.bearing, "input_args", None)
        if hub is not None:
            input_args.update(hub.soft_direct(_FILM_MODEL_PARAM_KEYS, warning=False))
        input_args.update(
            {
                key: model._input_args[key]
                for key in _FILM_MODEL_PARAM_KEYS
                if key in model._input_args
            }
        )
        return input_args

    def _freeze_reference_lambda(self):
        model = self.bearing.main_model
        if "lambda0" not in model.args:
            model.args["lambda0"] = float(model.args["lambda"])
        model.args["lambda"] = model.args["lambda0"]
        model.elem_manager.elems_args = model.args

    def _freeze_reference_viscosity(self):
        model = self.bearing.main_model
        model.args["miu0"] = float(self._miu0)
        model.args["miu"] = float(self._miu0)

    # ------------------------------------------------------------------
    # Node / element replacement
    # ------------------------------------------------------------------

    def _replace_nodes_and_elems(self):
        """Swap ``RectFilmNode`` -> ``ViscosityFilmNode`` and
        ``RectFilmElem`` -> ``ViscosityFilmElem`` in-place."""
        model = self.bearing.main_model

        # Build new nodes keeping coords, p, h
        old_nodes = model.node_manager.nodes  # dict {number: node}
        new_nodes = {}
        for num, old in old_nodes.items():
            vn = ViscosityFilmNode(old.coords, p=old.p, h=old.h)
            vn._number = old._number
            vn.freedom = old.freedom
            new_nodes[num] = vn

        # Build new elements, referencing new nodes
        old_elems = model.elem_manager.elems  # dict {number: elem}
        new_elems = {}
        for num, old_e in old_elems.items():
            enodes = {k: new_nodes[n.number] for k, n in old_e.nodes.items()}
            ve = ViscosityFilmElem.__new__(ViscosityFilmElem)
            # Replicate BaseElem init logic
            ve._nodes = enodes
            ve._nodes_number = len(enodes)
            ve._number = old_e._number
            ve._args = old_e._args
            ve._mapping = old_e._mapping
            ve._matrixs = {}
            ve._rights = {}
            ve.lx = old_e.lx
            ve.lz = old_e.lz
            ve.args = old_e.args
            new_elems[num] = ve

        # Replace in managers
        model.node_manager._nodes = new_nodes
        model.elem_manager._elems = new_elems

    # ------------------------------------------------------------------
    # Viscosity helpers
    # ------------------------------------------------------------------

    def _viscosity_from_temperature(
        self, temperature: Union[float, np.ndarray]
    ) -> Union[float, np.ndarray]:
        miu = self._miu0 * np.exp(-self.config.beta * (temperature - self._t_ref))
        return np.clip(miu, self.config.miu_min, self.config.miu_max)

    def _viscosity_from_temperature_nondim(
        self, temperature_nondim: Union[float, np.ndarray], scales: ThermalNondimScales
    ) -> Union[float, np.ndarray]:
        miu = scales.viscosity_from_temperature_nondim(temperature_nondim)
        return np.clip(miu, self.config.miu_min, self.config.miu_max)

    def _map_thermal_to_film(
        self, thermal_mesh, t_nodal: np.ndarray, mesh_data: Optional[dict] = None
    ) -> np.ndarray:
        """Map temperature from the thermal triangular mesh to film nodes.

        Returns an array of temperatures aligned with the film model node
        ordering.
        """
        if mesh_data is not None and "film_to_thermal_idx" in mesh_data:
            return t_nodal[mesh_data["film_to_thermal_idx"]]

        model = self.bearing.main_model
        film_nodes = list(model.nodes.values())
        r = model.args["r"]
        l_half = model.args["l"] / 2.0
        doflocs = _mesh_doflocs(thermal_mesh)
        tx = doflocs[0]
        tz = doflocs[1]

        t_film = np.empty(len(film_nodes), dtype=float)
        for i, node in enumerate(film_nodes):
            x_dim = node.coords[0] * r
            z_dim = node.coords[1] * l_half
            dist = (tx - x_dim) ** 2 + (tz - z_dim) ** 2
            t_film[i] = t_nodal[np.argmin(dist)]
        return t_film

    def _apply_miu_ratio_to_nodes(self, miu_field: np.ndarray):
        """Write per-node viscosity ratio (miu / miu0) to film nodes."""
        model = self.bearing.main_model
        for i, node in enumerate(model.nodes.values()):
            node_miu = max(float(miu_field[i]), _MIU_NUMERIC_FLOOR)
            node.miu_ratio = node_miu / self._miu0

    def _relaxed_miu_update(
        self, miu_field: np.ndarray, miu_target: np.ndarray, relax: float
    ):
        """Return the relaxed viscosity field and its relative update norm."""
        if self.config.miu_update == "log":
            old_safe = np.maximum(miu_field, _MIU_NUMERIC_FLOOR)
            target_safe = np.maximum(miu_target, _MIU_NUMERIC_FLOOR)
            step = float(relax) * (np.log(target_safe) - np.log(old_safe))
            if self.config.miu_update_max_ratio is not None:
                cap = float(np.log(self.config.miu_update_max_ratio))
                step = np.clip(step, -cap, cap)
            miu_new = np.exp(np.log(old_safe) + step)
            miu_new = np.minimum(miu_new, self.config.miu_max)
            if self.config.miu_min > 0.0:
                miu_new = np.maximum(miu_new, self.config.miu_min)
        else:
            miu_new = (1.0 - relax) * miu_field + relax * miu_target
        rel_err = float(
            np.max(np.abs(miu_new - miu_field))
            / max(float(np.max(np.abs(miu_field))), _MIU_NUMERIC_FLOOR)
        )
        return miu_new, rel_err

    def _map_miu_to_thermal(
        self,
        miu_field: np.ndarray,
        grid: dict,
        thermal_mesh,
        mesh_data: Optional[dict] = None,
    ) -> np.ndarray:
        """Map film-node viscosity field to thermal mesh nodes."""
        if mesh_data is not None and "thermal_to_film_idx" in mesh_data:
            return miu_field[mesh_data["thermal_to_film_idx"]]

        model = self.bearing.main_model
        r = model.args["r"]
        l_half = model.args["l"] / 2.0

        film_xs_dim = grid["film_xs"] * r
        film_zs_dim = grid["film_zs"] * l_half

        doflocs = _mesh_doflocs(thermal_mesh)
        tx = doflocs[0]
        tz = doflocs[1]
        miu_thermal = np.empty(tx.size, dtype=float)
        for j in range(tx.size):
            dist = (film_xs_dim - tx[j]) ** 2 + (film_zs_dim - tz[j]) ** 2
            miu_thermal[j] = miu_field[np.argmin(dist)]
        return miu_thermal

    def _get_thermal_viscosity(
        self, miu_field: np.ndarray, miu_mean: float, mesh_data: dict
    ) -> Union[float, np.ndarray]:
        """Return viscosity input for the thermal solver based on coupling mode."""
        if self.config.coupling == "full":
            return self._map_miu_to_thermal(
                miu_field, mesh_data["grid"], mesh_data["mesh"], mesh_data
            )
        return miu_mean

    def _sync_reference_film_args(self):
        """Refresh transformed film args while keeping Reynolds scaling at mu0."""
        model = self.bearing.main_model
        model.args["miu0"] = float(self._miu0)
        model.args["miu"] = float(self._miu0)
        model.args["lambda"] = float(model.args.get("lambda0", model.args["lambda"]))
        model.elem_manager.elems_args = model.args

    def _build_thermal_config_readonly(self, scales: ThermalNondimScales) -> dict:
        return {
            "args_nodim": bool(self.config.args_nodim),
            "beta": float(self.config.beta),
            "beta_nondim": float(scales.beta_nondim),
            "delta_t": float(scales.delta_t),
            "delta_t_scale": None
            if self.config.delta_t_scale is None
            else float(self.config.delta_t_scale),
            "t_ref": float(self._t_ref),
            "t_ref_nondim": float(scales.t_ref_nondim),
            "t_supply": float(scales.t_supply),
            "miu0": float(self._miu0),
        }

    def _build_structured_result_fields(
        self,
        model,
        t_film: np.ndarray,
        miu_field: np.ndarray,
        mesh_data: dict,
        *,
        t_film_nondim: Optional[np.ndarray] = None,
        scales: Optional[ThermalNondimScales] = None,
    ) -> Dict[str, np.ndarray]:
        grid = mesh_data["grid"]
        x_dim = np.asarray(grid["x_dim"], dtype=float)
        z_dim = np.asarray(grid["z_dim"], dtype=float)

        pressure_field = np.zeros((x_dim.size, z_dim.size), dtype=float)
        temperature_field = np.zeros_like(pressure_field)
        viscosity_field_grid = np.zeros_like(pressure_field)
        temperature_nondim_field = np.zeros_like(pressure_field)

        p_nodal = (
            np.array([node.p for node in model.nodes.values()], dtype=float)
            * mesh_data["ps"]
        )
        pressure_field[grid["ix"], grid["iz"]] = p_nodal
        temperature_field[grid["ix"], grid["iz"]] = np.asarray(t_film, dtype=float)
        viscosity_field_grid[grid["ix"], grid["iz"]] = np.asarray(
            miu_field, dtype=float
        )

        fields = {
            "field_x": x_dim,
            "field_z": z_dim,
            "pressure_field": pressure_field,
            "temperature_field": temperature_field,
            "viscosity_field_grid": viscosity_field_grid,
        }
        if scales is not None:
            fields.update(
                {
                    "pressure_nondim_field": pressure_field / float(scales.ps),
                    "viscosity_ratio_field": viscosity_field_grid / float(scales.miu0),
                    "field_x_nondim": x_dim / float(scales.r),
                    "field_z_nondim": z_dim / (float(scales.l) / 2.0),
                }
            )
            if t_film_nondim is None:
                t_supply = (
                    self.config.t_supply
                    if self.config.t_supply is not None
                    else self.config.t_in
                )
                t_film_nondim = scales.temperature_to_nondim(t_film, t_supply)
            temperature_nondim_field[grid["ix"], grid["iz"]] = np.asarray(
                t_film_nondim, dtype=float
            )
            fields["temperature_nondim_field"] = temperature_nondim_field
        return fields

    def _collect_orifice_info(self):
        """Return explicit nondimensional point-source data from bearing orifices.

        The nondimensional thermal core consumes
        ``(x_bar, z_bar, q_bar, flow_projection)``.
        Tuple-form flow data is unsupported because its dimensional
        coordinates and volumetric flow are ambiguous at this
        boundary.

        Returns an empty list if no orifices are present.
        """
        model = self.bearing.main_model
        result = []
        for sm in self.bearing.simple_models:
            if hasattr(sm, "flow_info"):
                info = sm.flow_info(model)
                for item in info.get("flow_params", []):
                    required = {"position_nondim", "q_nondim"}
                    missing = required.difference(item)
                    if missing:
                        raise ValueError(
                            "Orifice flow_info is missing explicit thermal fields: "
                            + ", ".join(sorted(missing))
                        )
                    position = np.asarray(
                        item["position_nondim"], dtype=float
                    ).reshape(-1)
                    if position.size != 2:
                        raise ValueError(
                            "position_nondim must contain exactly two values"
                        )
                    result.append(
                        (
                            float(position[0]),
                            float(position[1]),
                            float(item["q_nondim"]),
                            normalize_flow_projection(
                                item.get("flow_projection", "nearest_node")
                            ),
                        )
                    )

        return result

    # ------------------------------------------------------------------
    # Public interface  (delegates to bearing)
    # ------------------------------------------------------------------

    def _reset_for_owner(self) -> None:
        """Reset the coupled solver for its owning bearing or simulation."""

        self._lifecycle.fail()
        self.bearing._reset_for_owner()
        # reset all viscosity ratios to 1.0
        for node in self.bearing.main_model.nodes.values():
            node.miu_ratio = 1.0
        self._last_thermal = {}
        self._strategy_last_field = None
        self._temperature_prev = None
        self._pending_input = None
        self._latest_output = None
        self._latest_result = None
        self._failure = None
        self._convergence_status = ConvergenceStatus.pending(
            "input not evaluated"
        )
        self._lifecycle.reset()

    def input(self, dto: BearingInput) -> None:
        """Latch one typed sample without solving pressure or temperature."""

        self._lifecycle.require_input_slot()
        if not isinstance(dto, BearingInput):
            raise TypeError("thermal bearing input must be BearingInput")
        if dto.unit_system is not UnitSystem.coerce(self.unit_system):
            raise ValueError(
                "thermal bearing input unit_system does not match runtime"
            )
        self._pending_input = dto
        self._latest_output = None
        self._latest_result = None
        self._convergence_status = ConvergenceStatus.pending(
            "input not evaluated"
        )
        self._lifecycle.latch()

    def calc_is_finished(self, *args, **kwargs):
        bearing_finished = bool(self.bearing.calc_is_finished(*args, **kwargs))
        if not self._last_thermal:
            return bearing_finished
        return bearing_finished and bool(self._last_thermal.get("converged", False))

    def _solve_coupled(self, *args, transient=False, temperature_prev=None, **kwargs):
        if self._convergence_profile is not None:
            return solve_strategy(
                self, transient=transient, temperature_prev=temperature_prev,
                solver_used=kwargs.get("solver_used", "direct"),
                initial_miu_field=kwargs.get("initial_miu_field"),
            )
        if self.config.heat_partition_steps is not None:
            return self._solve_coupled_continuation(
                *args,
                transient=transient,
                temperature_prev=temperature_prev,
                **kwargs,
            )
        return self._solve_coupled_for_method(
            *args,
            transient=transient,
            temperature_prev=temperature_prev,
            **kwargs,
        )

    def _solve_coupled_for_method(
        self,
        *args,
        transient=False,
        temperature_prev=None,
        initial_miu_field: Optional[np.ndarray] = None,
        initial_temperature: Optional[np.ndarray] = None,
        **kwargs,
    ):
        iter_method = self.config.iter_method
        if iter_method == "newton":
            return self._solve_coupled_newton(
                *args,
                transient=transient,
                temperature_prev=temperature_prev,
                solver_used="newton",
                initial_miu_field=initial_miu_field,
                initial_temperature=initial_temperature,
                **kwargs,
            )
        if iter_method == "direct_then_newton":
            fixed_result = self._solve_coupled_fixed_point(
                *args,
                transient=transient,
                temperature_prev=temperature_prev,
                solver_used="direct",
                initial_miu_field=initial_miu_field,
                **kwargs,
            )
            if fixed_result.get("thermal_converged", False):
                return fixed_result
            return self._solve_coupled_newton(
                *args,
                transient=transient,
                temperature_prev=temperature_prev,
                solver_used="direct_then_newton",
                initial_miu_field=np.asarray(
                    fixed_result["viscosity_field"], dtype=float
                ),
                initial_temperature=np.asarray(
                    fixed_result["temperature"], dtype=float
                ),
                **kwargs,
            )
        return self._solve_coupled_fixed_point(
            *args,
            transient=transient,
            temperature_prev=temperature_prev,
            solver_used="direct",
            initial_miu_field=initial_miu_field,
            **kwargs,
        )

    def _solve_coupled_continuation(
        self, *args, transient=False, temperature_prev=None, **kwargs
    ):
        original_heat_partition = float(self.config.heat_partition)
        schedule = tuple(float(value) for value in self.config.heat_partition_steps)
        initial_miu_field = None
        initial_temperature = None
        completed_steps = []
        result = None
        try:
            for heat_partition in schedule:
                self.config.heat_partition = float(heat_partition)
                result = self._solve_coupled_for_method(
                    *args,
                    transient=transient,
                    temperature_prev=temperature_prev,
                    initial_miu_field=initial_miu_field,
                    initial_temperature=initial_temperature,
                    **kwargs,
                )
                completed_steps.append(float(heat_partition))
                initial_miu_field = np.asarray(
                    result["viscosity_field"], dtype=float
                ).copy()
                initial_temperature = np.asarray(
                    result["temperature"], dtype=float
                ).copy()
                if not bool(result.get("thermal_converged", False)):
                    break
        finally:
            self.config.heat_partition = original_heat_partition

        if result is None:
            raise RuntimeError("heat_partition_steps produced no thermal solve")
        result["thermal_continuation_steps"] = completed_steps
        result["thermal_continuation_target"] = original_heat_partition
        self._last_thermal["continuation_steps"] = completed_steps
        self._last_thermal["continuation_target"] = original_heat_partition
        return result

    def _thermal_target_from_solution(self, thermal: dict, mesh_data: dict):
        t_film = self._map_thermal_to_film(
            thermal["mesh"], thermal["temperature"], mesh_data
        )
        t_film_nondim = None
        if "temperature_nondim" in thermal and "scales" in thermal:
            t_film_nondim = self._map_thermal_to_film(
                thermal["mesh"], thermal["temperature_nondim"], mesh_data
            )
            miu_target = self._viscosity_from_temperature_nondim(
                t_film_nondim, thermal["scales"]
            )
        else:
            miu_target = self._viscosity_from_temperature(t_film)
        return t_film, t_film_nondim, miu_target

    def _thermal_output_coordinates(self, thermal: dict, mesh_data: dict):
        """Return public thermal mesh coordinates for this wrapper."""
        return thermal["mesh"].p[0].copy(), thermal["mesh"].p[1].copy()

    def _build_coupled_result(
        self,
        hydro: dict,
        thermal: dict,
        mesh_data: dict,
        t_film: np.ndarray,
        t_film_nondim: Optional[np.ndarray],
        miu_field: np.ndarray,
        miu_mean: float,
        relax_controller: AdaptiveDampController,
        *,
        converged: bool,
        n_iter: int,
        transient: bool,
        solver_used: str,
        newton_iterations: int = 0,
        newton_residual: float = np.nan,
        newton_line_search_steps: int = 0,
        direct_diagnostics: Optional[dict] = None,
    ):
        model = self.bearing.main_model
        scales = thermal.get("scales")
        self._last_thermal = {
            "t_eff": float(thermal["t_eff"]),
            "viscosity": float(miu_mean),
            "converged": bool(converged),
            "iterations": int(n_iter),
            "viscosity_field": miu_field.copy(),
            "relax": float(relax_controller.value),
            "relax_history": list(relax_controller.history),
            "adaptive_damp_enabled": bool(relax_controller.enabled),
            "solver_used": str(solver_used),
            "newton_iterations": int(newton_iterations),
            "newton_residual": float(newton_residual),
            "newton_line_search_steps": int(newton_line_search_steps),
            **(direct_diagnostics or {}),
        }

        temperature_x, temperature_z = self._thermal_output_coordinates(
            thermal, mesh_data
        )
        if getattr(self, "_output_capture_fields", ()):
            # Cache already-computed native DOFs; checkpoint/restore owns this
            # attribute together with the rest of the thermal runtime state.
            capture_basis = mesh_data["basis"]
            capture_coordinates = np.asarray(capture_basis.doflocs, dtype=float).T.copy()
            if self.config.args_nodim:
                capture_coordinates[:, 0] *= float(model.args["r"])
                capture_coordinates[:, 1] *= float(model.args["l"]) / 2.0
            self._captured_thermal = {
                "temperature": np.asarray(thermal["temperature"], dtype=float).copy(),
                "coordinates": capture_coordinates,
                "cells": np.asarray(capture_basis.element_dofs.T, dtype=np.int64).copy(),
                "viscosity": np.asarray(miu_field, dtype=float).copy(),
            }
        result = dict(hydro)
        result.update(
            {
                "t_eff": self._last_thermal["t_eff"],
                "viscosity": self._last_thermal["viscosity"],
                "thermal_converged": self._last_thermal["converged"],
                "thermal_iterations": self._last_thermal["iterations"],
                "thermal_relax": self._last_thermal["relax"],
                "thermal_relax_history": self._last_thermal["relax_history"],
                "thermal_adaptive_damp_enabled": self._last_thermal[
                    "adaptive_damp_enabled"
                ],
                "thermal_solver_used": self._last_thermal["solver_used"],
                "thermal_newton_iterations": self._last_thermal[
                    "newton_iterations"
                ],
                "thermal_newton_residual": self._last_thermal["newton_residual"],
                "thermal_newton_line_search_steps": self._last_thermal[
                    "newton_line_search_steps"
                ],
                "temperature": thermal["temperature"],
                "temperature_film": t_film,
                "temperature_x": temperature_x,
                "temperature_z": temperature_z,
                "viscosity_field": miu_field.copy(),
                "q_orifice_total": thermal.get("q_orifice_total", 0.0),
                "q_orifice_total_vol": thermal.get("q_orifice_total_vol", 0.0),
                "q_orifice_total_nondim": thermal.get(
                    "q_orifice_total_nondim", 0.0
                ),
                "thermal_transient": bool(transient),
                "thermal_diagnostics": dict(direct_diagnostics or {}),
            }
        )
        if "temperature_nondim" in thermal:
            result.update(
                {
                    "temperature_nondim": thermal["temperature_nondim"],
                    "temperature_film_nondim": t_film_nondim,
                    "t_eff_nondim": thermal["t_eff_nondim"],
                    "qx_nondim": thermal["qx_nondim"],
                    "qz_nondim": thermal["qz_nondim"],
                    "heat_source_nondim": thermal["heat_source_nondim"],
                    "beta_nondim": thermal["scales"].beta_nondim,
                    "t_ref_nondim": thermal["scales"].t_ref_nondim,
                    "delta_t": thermal["scales"].delta_t,
                    "miu0": self._miu0,
                    "thermal_config_readonly": self._build_thermal_config_readonly(
                        thermal["scales"]
                    ),
                    "thermal_scales": thermal["scales"],
                }
            )
        result.update(
            self._build_structured_result_fields(
                model,
                t_film,
                miu_field,
                mesh_data,
                t_film_nondim=t_film_nondim,
                scales=scales,
            )
        )
        self.post_process.update(result)
        return result

    def _solve_coupled_fixed_point(
        self,
        *args,
        transient=False,
        temperature_prev=None,
        solver_used="direct",
        initial_miu_field: Optional[np.ndarray] = None,
        _strategy_tracker=None,
        _strategy_forces=None,
        **kwargs,
    ):
        model = self.bearing.main_model
        n_nodes = len(model.nodes)

        # Initial viscosity field = uniform reference
        if initial_miu_field is None or np.asarray(initial_miu_field).size != n_nodes:
            miu_field = np.full(n_nodes, self._miu0, dtype=float)
        else:
            miu_field = np.asarray(initial_miu_field, dtype=float).reshape(-1).copy()
        relax_controller = AdaptiveDampController(
            self.config.relax, self.config.adaptive_damp
        )
        converged = False
        n_iter = 0

        # Build mesh once per coupled solve from the current film geometry.
        # Rotor eccentricity and tank updates change node.h through input(), so
        # reusing the grid captured at wrapper construction would make the
        # energy equation use stale film thickness.
        self._thermal_grid = _build_film_grid(model)
        mesh_data = self.thermal_model.build_mesh(model, self._thermal_grid)

        def evaluate_field(field):
            """Return matched pressure and temperature at one viscosity field."""
            # Apply viscosity field to nodes and keep reference lambda fixed.
            self._apply_miu_ratio_to_nodes(field)
            mean = float(np.mean(field))
            self._sync_reference_film_args()
            hydro_result = self.bearing._solve_raw()
            orifice_data = self._collect_orifice_info()
            self.thermal_model.update_pressure_gradients(model, mesh_data)
            miu_visc = self._get_thermal_viscosity(field, mean, mesh_data)
            thermal_result = self.thermal_model.solve(
                model,
                miu_visc,
                mesh_data,
                orifice_data,
                temperature_prev=temperature_prev,
                transient=transient,
            )
            if _strategy_forces is not None and hydro_result.get("force") is not None:
                _strategy_forces.append(np.asarray(hydro_result["force"], dtype=float)
                                        .reshape(-1)[:2].copy())
            if _strategy_tracker is not None:
                _, _, tracked_target = self._thermal_target_from_solution(thermal_result, mesh_data)
                _strategy_tracker(field_residual(field, tracked_target), field)
            return hydro_result, thermal_result, mean

        def field_residual(field, target):
            error = float(np.max(np.abs(target - field)) / max(np.max(np.abs(field)), 1e-12))
            return error if np.isfinite(error) else float("inf")

        residual_history = []
        final_evaluated = False
        fixed_point_converged = False
        for i in range(self.config.max_iter):
            n_iter = i + 1
            hydro, thermal, miu_mean = evaluate_field(miu_field)
            _, _, miu_target = self._thermal_target_from_solution(thermal, mesh_data)
            defect = field_residual(miu_field, miu_target)
            relax = relax_controller.value
            miu_new, rel_err = self._relaxed_miu_update(
                miu_field, miu_target, relax
            )
            residual_history.append({
                "iteration": n_iter,
                "relax": float(relax),
                "step_residual": float(rel_err),
                "fixed_point_residual": defect,
                "energy_residual": float(thermal.get("energy_residual", 0.0)),
                "temperature_clip_count": int(thermal.get("temperature_clip_count", 0)),
                "raw_temperature_min": float(thermal.get("raw_temperature_min", np.min(thermal["temperature"]))),
                "raw_temperature_max": float(thermal.get("raw_temperature_max", np.max(thermal["temperature"]))),
                "pressure_converged": bool(self.bearing.calc_is_finished()),
            })
            miu_field = miu_new
            # Compare undamped defects: shrinking the step must not masquerade
            # as an improvement of the coupled equations.
            relax_controller.update(defect)
            final_evaluated = False

            if rel_err < self.config.tol:
                # Preserve the normal final solve, but verify its actual
                # fixed-point defect before publishing success.  If a small
                # relaxation caused an early stop, use the remaining budget.
                hydro, thermal, miu_mean = evaluate_field(miu_field)
                final_evaluated = True
                _, _, target = self._thermal_target_from_solution(thermal, mesh_data)
                if field_residual(miu_field, target) < self.config.tol:
                    fixed_point_converged = True
                    break

        if not final_evaluated:
            hydro, thermal, miu_mean = evaluate_field(miu_field)
        t_film, t_film_nondim, target = self._thermal_target_from_solution(
            thermal, mesh_data
        )
        final_defect = field_residual(miu_field, target)
        pressure_converged = bool(self.bearing.calc_is_finished())
        energy_residual = float(thermal.get("energy_residual", 0.0))
        energy_converged = bool(np.isfinite(energy_residual) and energy_residual < self.config.tol)
        converged = bool(fixed_point_converged and pressure_converged and energy_converged)
        failure_reason = (
            "" if converged else
            "fixed_point_iteration_limit" if not fixed_point_converged else
            "pressure_not_converged" if not pressure_converged else
            "temperature_clipping_energy_residual"
        )
        direct_diagnostics = {
            "fixed_point_residual": final_defect,
            "fixed_point_converged": fixed_point_converged,
            "energy_residual": energy_residual,
            "energy_converged": energy_converged,
            "pressure_converged": pressure_converged,
            "temperature_clip_count": int(thermal.get("temperature_clip_count", 0)),
            "raw_temperature_min": float(thermal.get("raw_temperature_min", np.min(thermal["temperature"]))),
            "raw_temperature_max": float(thermal.get("raw_temperature_max", np.max(thermal["temperature"]))),
            "failure_reason": failure_reason,
            "residual_history": residual_history,
        }
        return self._build_coupled_result(
            hydro,
            thermal,
            mesh_data,
            t_film,
            t_film_nondim,
            miu_field,
            miu_mean,
            relax_controller,
            converged=converged,
            n_iter=n_iter,
            transient=transient,
            solver_used=solver_used,
            direct_diagnostics=direct_diagnostics,
        )

    def _solve_coupled_anderson(self, stage, start_field, transient, temperature_prev,
                               solver_used, tracker, record_force=True):
        """Anderson-accelerated outer loop; returns ALB's coupled result dict."""
        model = self.bearing.main_model
        n_nodes = len(model.nodes)
        if start_field is None or np.asarray(start_field).size != n_nodes:
            miu_field = np.full(n_nodes, self._miu0, dtype=float)
        else:
            miu_field = np.asarray(start_field, dtype=float).reshape(-1).copy()
        relax_controller = AdaptiveDampController(stage["relax"], self.config.adaptive_damp)
        self._thermal_grid = _build_film_grid(model)
        mesh_data = self.thermal_model.build_mesh(model, self._thermal_grid)

        def evaluate_field(field):
            """Evaluate the same pressure/energy map as the Picard path."""
            self._apply_miu_ratio_to_nodes(field)
            mean = float(np.mean(field))
            self._sync_reference_film_args()
            hydro_result = self.bearing._solve_raw()
            orifice_data = self._collect_orifice_info()
            self.thermal_model.update_pressure_gradients(model, mesh_data)
            miu_visc = self._get_thermal_viscosity(field, mean, mesh_data)
            thermal_result = self.thermal_model.solve(
                model, miu_visc, mesh_data, orifice_data,
                temperature_prev=temperature_prev, transient=transient)
            return hydro_result, thermal_result, mean

        def field_residual(field, target):
            error = float(np.max(np.abs(target - field)) / max(np.max(np.abs(field)), 1e-12))
            return error if np.isfinite(error) else float("inf")

        floor = _MIU_NUMERIC_FLOOR
        # Positive log-viscosity coordinates make the step cap multiplicative.
        ratio = stage.get("step_cap_ratio")
        cap = float(np.log(ratio)) if ratio is not None else None
        accelerator = IQNILSAccelerator(stage["relax"], max_columns=stage["depth"])
        accelerator.begin_step()
        best_defect = float("inf")
        history, forces = [], []
        converged_fp = False
        n_iter = 0
        hydro = thermal = miu_mean = None
        for i in range(int(stage["max_iter"])):
            n_iter = i + 1
            hydro, thermal, miu_mean = evaluate_field(miu_field)
            force = hydro.get("force") if isinstance(hydro, dict) else None
            if record_force and force is not None:
                forces.append(np.asarray(force, dtype=float).reshape(-1)[:2].copy())
            _, _, miu_target = self._thermal_target_from_solution(thermal, mesh_data)
            defect = field_residual(miu_field, miu_target)
            tracker(defect, miu_field)
            entry = {"iteration": n_iter, "relax": float(stage["relax"]), "fixed_point_residual": defect,
                     "energy_residual": float(thermal.get("energy_residual", 0.0)),
                     "temperature_clip_count": int(thermal.get("temperature_clip_count", 0)),
                     "raw_temperature_min": float(thermal.get("raw_temperature_min", np.min(thermal["temperature"]))),
                     "raw_temperature_max": float(thermal.get("raw_temperature_max", np.max(thermal["temperature"]))),
                     "pressure_converged": bool(self.bearing.calc_is_finished())}
            if defect < self.config.tol:
                entry.update(step_type="accept", step_residual=0.0)
                history.append(entry)
                converged_fp = True
                break
            step_type = None
            growth = stage.get("restart_growth")
            if not np.isfinite(defect) or (growth is not None and defect > growth * best_defect):
                accelerator.begin_step()
                step_type = "restart_growth"
            best_defect = min(best_defect, defect)
            x, g = np.log(np.maximum(miu_field, floor)), np.log(np.maximum(miu_target, floor))
            x_new = accelerator.update(x, g, g - x)
            if not np.all(np.isfinite(x_new)):
                accelerator.begin_step()
                x_new = accelerator.update(x, g, g - x)
                step_type = "restart_nonfinite"
            columns = len(accelerator._residuals) - 1
            step_type = step_type or ("relaxed" if columns == 0 else "anderson")
            capped = 0
            if cap is not None:
                capped = int(np.count_nonzero(np.abs(x_new - x) > cap))
                if capped and stage.get("restart_on_cap", False):
                    # The capped step is not the step the secant model asked for.
                    accelerator.begin_step()
                x_new = x + np.clip(x_new - x, -cap, cap)
            miu_new = np.minimum(np.exp(x_new), self.config.miu_max)
            if self.config.miu_min > 0.0:
                miu_new = np.maximum(miu_new, self.config.miu_min)
            entry.update(step_type=step_type, capped_nodes=capped,
                         restarted_on_cap=bool(capped and stage["restart_on_cap"]),
                         step_residual=float(np.max(np.abs(miu_new - miu_field))
                                             / max(float(np.max(np.abs(miu_field))), floor)))
            history.append(entry)
            miu_field = miu_new

        if not converged_fp:
            hydro, thermal, miu_mean = evaluate_field(miu_field)
            force = hydro.get("force") if isinstance(hydro, dict) else None
            if record_force and force is not None:
                forces.append(np.asarray(force, dtype=float).reshape(-1)[:2].copy())
        t_film, t_film_nondim, target = self._thermal_target_from_solution(thermal, mesh_data)
        final_defect = field_residual(miu_field, target)
        if not converged_fp:
            tracker(final_defect, miu_field)
        pressure_converged = bool(self.bearing.calc_is_finished())
        energy_residual = float(thermal.get("energy_residual", 0.0))
        energy_converged = bool(np.isfinite(energy_residual) and energy_residual < self.config.tol)
        converged = bool(converged_fp and pressure_converged and energy_converged)
        failure_reason = ("" if converged else
                          "fixed_point_iteration_limit" if not converged_fp else
                          "pressure_not_converged" if not pressure_converged else
                          "temperature_clipping_energy_residual")
        force_change = None
        if len(forces) >= 2:
            force_change = float(np.linalg.norm(forces[-1] - forces[-2]) / max(np.linalg.norm(forces[-1]), 1e-30))
        diagnostics = {
            "fixed_point_residual": final_defect, "fixed_point_converged": converged_fp,
            "energy_residual": energy_residual, "energy_converged": energy_converged,
            "pressure_converged": pressure_converged,
            "temperature_clip_count": int(thermal.get("temperature_clip_count", 0)),
            "raw_temperature_min": float(thermal.get("raw_temperature_min", np.min(thermal["temperature"]))),
            "raw_temperature_max": float(thermal.get("raw_temperature_max", np.max(thermal["temperature"]))),
            "failure_reason": failure_reason, "residual_history": history,
            "force_change_last": force_change,
        }
        return self._build_coupled_result(
            hydro, thermal, mesh_data, t_film, t_film_nondim, miu_field, miu_mean,
            relax_controller, converged=converged, n_iter=n_iter, transient=transient,
            solver_used=solver_used, direct_diagnostics=diagnostics)


    def _solve_coupled_newton(
        self,
        *args,
        transient=False,
        temperature_prev=None,
        solver_used="newton",
        initial_miu_field: Optional[np.ndarray] = None,
        initial_temperature: Optional[np.ndarray] = None,
        **kwargs,
    ):
        """Run the compatibility-only segregated thermal quasi-Newton path.

        New configurations should use ``iter_method='direct'``. This path is
        retained without a runtime warning until a later versioned removal.
        """

        model = self.bearing.main_model
        n_nodes = len(model.nodes)
        if initial_miu_field is None or np.asarray(initial_miu_field).size != n_nodes:
            miu_field = np.full(n_nodes, self._miu0, dtype=float)
        else:
            miu_field = np.asarray(initial_miu_field, dtype=float).reshape(-1).copy()
        relax_controller = AdaptiveDampController(
            self.config.relax, self.config.adaptive_damp
        )
        converged = False
        n_iter = 0
        temperature_guess = (
            None
            if initial_temperature is None
            else np.asarray(initial_temperature, dtype=float).reshape(-1).copy()
        )
        newton_iterations_total = 0
        newton_line_search_steps_total = 0
        newton_residual = np.nan

        self._thermal_grid = _build_film_grid(model)
        mesh_data = self.thermal_model.build_mesh(model, self._thermal_grid)

        for i in range(self.config.max_iter):
            n_iter = i + 1
            self._apply_miu_ratio_to_nodes(miu_field)
            miu_mean = float(np.mean(miu_field))
            self._sync_reference_film_args()
            hydro = self.bearing._solve_raw()
            orifice_data = self._collect_orifice_info()
            self.thermal_model.update_pressure_gradients(model, mesh_data)
            miu_visc = self._get_thermal_viscosity(miu_field, miu_mean, mesh_data)
            thermal = self.thermal_model.solve_segregated_newton(
                model,
                miu_visc,
                mesh_data,
                orifice_data,
                temperature_prev=temperature_prev,
                transient=transient,
                temperature_initial=temperature_guess,
                miu0=self._miu0,
                t_ref=self._t_ref,
            )
            temperature_guess = np.asarray(thermal["temperature"], dtype=float).copy()
            newton_iterations_total += int(thermal.get("newton_iterations", 0))
            newton_line_search_steps_total += int(
                thermal.get("newton_line_search_steps", 0)
            )
            newton_residual = float(thermal.get("newton_residual", np.nan))
            subsolve_converged = bool(thermal.get("newton_converged", False))
            subsolve_iterations = int(thermal.get("newton_iterations", 0))
            subsolve_hit_limit = (
                subsolve_iterations >= int(self.config.thermal_newton_max_iter)
            )
            hard_residual = max(1e-2, 100.0 * float(self.config.tol))
            hard_failure = (not subsolve_converged) and (
                (not np.isfinite(newton_residual))
                or (subsolve_iterations < int(self.config.thermal_newton_max_iter))
                or (subsolve_hit_limit and newton_residual > hard_residual)
            )
            if hard_failure:
                t_film, t_film_nondim, _ = self._thermal_target_from_solution(
                    thermal, mesh_data
                )
                return self._build_coupled_result(
                    hydro,
                    thermal,
                    mesh_data,
                    t_film,
                    t_film_nondim,
                    miu_field,
                    miu_mean,
                    relax_controller,
                    converged=False,
                    n_iter=n_iter,
                    transient=transient,
                    solver_used=solver_used,
                    newton_iterations=newton_iterations_total,
                    newton_residual=newton_residual,
                    newton_line_search_steps=newton_line_search_steps_total,
                )

            _, _, miu_target = self._thermal_target_from_solution(thermal, mesh_data)

            relax = relax_controller.value
            miu_new, rel_err = self._relaxed_miu_update(
                miu_field, miu_target, relax
            )
            miu_field = miu_new
            relax_controller.update(rel_err)
            if subsolve_converged and rel_err < self.config.tol:
                converged = True
                break

        self._apply_miu_ratio_to_nodes(miu_field)
        miu_mean = float(np.mean(miu_field))
        self._sync_reference_film_args()
        hydro = self.bearing._solve_raw()
        orifice_data = self._collect_orifice_info()
        self.thermal_model.update_pressure_gradients(model, mesh_data)
        miu_visc = self._get_thermal_viscosity(miu_field, miu_mean, mesh_data)
        thermal = self.thermal_model.solve_segregated_newton(
            model,
            miu_visc,
            mesh_data,
            orifice_data,
            temperature_prev=temperature_prev,
            transient=transient,
            temperature_initial=temperature_guess,
            miu0=self._miu0,
            t_ref=self._t_ref,
        )
        newton_iterations_total += int(thermal.get("newton_iterations", 0))
        newton_line_search_steps_total += int(
            thermal.get("newton_line_search_steps", 0)
        )
        newton_residual = float(thermal.get("newton_residual", np.nan))
        t_film, t_film_nondim, _ = self._thermal_target_from_solution(
            thermal, mesh_data
        )
        return self._build_coupled_result(
            hydro,
            thermal,
            mesh_data,
            t_film,
            t_film_nondim,
            miu_field,
            miu_mean,
            relax_controller,
            converged=bool(converged and thermal.get("newton_converged", False)),
            n_iter=n_iter,
            transient=transient,
            solver_used=solver_used,
            newton_iterations=newton_iterations_total,
            newton_residual=newton_residual,
            newton_line_search_steps=newton_line_search_steps_total,
        )

    def initialize_thermal_state(self, *args, **kwargs):
        """Solve a steady thermal field and store it as the transient initial state."""
        result = self._solve_coupled(
            *args, transient=False, temperature_prev=None, **kwargs
        )
        if not bool(result.get("thermal_converged", False)):
            raise RuntimeError(
                "Steady thermal initialization did not converge; "
                "transient state was not updated"
            )
        self._temperature_prev = np.asarray(result["temperature"], dtype=float).copy()
        return result

    def _solve_thermal_raw(
        self,
        *args,
        nodim: Optional[bool] = None,
        **kwargs,
    ):
        if nodim is None:
            nodim = True
        kwargs["nodim"] = nodim

        if not self.config.transient_enabled:
            return self._solve_coupled(
                *args, transient=False, temperature_prev=None, **kwargs
            )

        if self.config.dt is None or self.config.dt <= 0:
            raise ValueError("Transient thermal output requires ThermalConfig.dt > 0")

        if self._temperature_prev is None:
            return self.initialize_thermal_state(*args, **kwargs)

        result = self._solve_coupled(
            *args,
            transient=True,
            temperature_prev=self._temperature_prev,
            **kwargs,
        )
        if not bool(result.get("thermal_converged", False)):
            raise RuntimeError(
                "Transient thermal step did not converge; previous state was retained"
            )
        self._temperature_prev = np.asarray(result["temperature"], dtype=float).copy()
        return result

    def evaluate(self) -> None:
        """Run exactly one coupled pressure/thermal calculation."""

        dto = self._pending_input
        try:
            with self._lifecycle.evaluation():
                assert dto is not None
                self.bearing._prepare_raw(dto)
                raw = self._solve_thermal_raw(
                    nodim=dto.unit_system is UnitSystem.NONDIMENSIONAL
                )
                force = validate_bearing_output(raw)
                self._latest_output = BearingOutput(
                    force,
                    dto.time,
                    dto.unit_system,
                )
                converged = bool(raw.get("thermal_converged", False))
                thermal_diagnostics = raw.get("thermal_diagnostics", {})
                direct_residual = max(
                    float(thermal_diagnostics.get("fixed_point_residual", 0.0)),
                    float(thermal_diagnostics.get("energy_residual", 0.0)),
                )
                self._convergence_status = (
                    ConvergenceStatus(
                        residual=min(direct_residual, float(np.finfo(float).max)),
                        converged=converged,
                        iterations=int(raw.get("thermal_iterations", 0)),
                        message=(
                            "coupled pressure/thermal calculation finished" if converged
                            else str(thermal_diagnostics.get("failure_reason", "did not converge"))
                        ),
                    )
                    if thermal_diagnostics else ConvergenceStatus(
                        residual=0.0,
                        converged=True,
                        iterations=int(raw.get("thermal_iterations", 0)),
                        message="coupled pressure/thermal calculation finished",
                    )
                    if converged
                    else ConvergenceStatus.pending(
                        "coupled pressure/thermal calculation did not converge"
                    )
                )
                self._latest_result = result_snapshot(
                    {
                        "force": self._latest_output.force,
                        "friction": float(raw.get("friction", 0.0)),
                        "t_eff": float(raw.get("t_eff", np.nan)),
                        "temperature": raw.get("temperature"),
                        "viscosity_field": raw.get("viscosity_field"),
                        "pressure": np.asarray(
                            self.bearing.main_model.latest_result,
                            dtype=float,
                        ).copy(),
                        "film_thickness": np.asarray(
                            [
                                node.h
                                for node in self.bearing.main_model.nodes.values()
                            ],
                            dtype=float,
                        ),
                        "q_orifice_total": float(
                            raw.get("q_orifice_total_vol", 0.0)
                        ),
                    },
                    {
                        "schema": "alb.thermal-bearing-result.v1",
                        "time": dto.time,
                        "unit_system": dto.unit_system.value,
                        "converged": converged,
                        "iterations": int(raw.get("thermal_iterations", 0)),
                        "transient": bool(raw.get("thermal_transient", False)),
                        "thermal_diagnostics": thermal_diagnostics,
                        **self.bearing.main_model.discretization_metadata(),
                        "temperature_dofs": int(
                            np.asarray(raw.get("temperature"), dtype=float).size
                        ),
                    },
                )
                self._pending_input = None
        except BaseException as exc:
            self._latest_output = None
            self._latest_result = None
            self._failure = result_snapshot(
                {},
                {
                    "schema": "alb.thermal-bearing-failure.v1",
                    "phase": "evaluate",
                    "error_type": type(exc).__name__,
                    "message": sanitize_exception_message(exc),
                    "unit_system": UnitSystem.coerce(self.unit_system).value,
                    "node_link": self.node_link,
                },
            )
            raise

    def output(self) -> BearingOutput:
        """Return the completed immutable output without recalculation."""

        self._lifecycle.require_output()
        assert self._latest_output is not None
        return self._latest_output

    def step(self, dto: BearingInput) -> BearingOutput:
        """Compose input, evaluation, and read-only output."""

        self.input(dto)
        self.evaluate()
        return self.output()

    def result_snapshot(self) -> ResultBundle:
        """Return the latest immutable pressure/thermal result."""

        self._lifecycle.require_output()
        assert self._latest_result is not None
        return self._latest_result

    def failure_snapshot(self) -> ResultBundle:
        """Return the latest sealed calculation failure."""

        if self._failure is None:
            raise RuntimeError("no thermal bearing failure is available")
        return self._failure

    def checkpoint(self) -> RuntimeCheckpoint:
        """Return an opaque token of the committed thermal-bearing state.

        Added in ALB 0.4.7 for checkpointed trials of the predictor-corrector
        integrator. The token captures the wrapper (transient temperature
        memory ``_temperature_prev``, the latest thermal record
        ``_last_thermal`` with its viscosity field, the film grid, lifecycle,
        latest output, result and convergence status), the thermal
        post-processing record, and the thermal configuration (whose
        ``heat_partition`` a continuation schedule changes temporarily). The
        wrapped film runtime contributes its own token, including the node
        viscosity ratios. Every coupled solve starts from the reference
        viscosity by default, or the last converged field with an opt-in
        strategy. The warm-start field is included in the token and cleared
        by owner reset. Every solve rebuilds the mesh from the current film, so
        ``restore`` makes the next evaluation bit-for-bit equal to one
        without trials. The scikit-fem thermal model holds only its
        configuration and is not copied.
        """

        bearing = self.bearing
        return RuntimeCheckpoint(
            self,
            [self, self._lifecycle, self.post_process, self.config],
            [(bearing, bearing.checkpoint())],
        )

    def restore(self, token: object) -> None:
        """Restore the state captured by :meth:`checkpoint`."""

        warned = self._strategy_eccentricity_warned
        require_checkpoint_token(token).restore(self)
        # Emitted warnings are external events, so rollback must not repeat them.
        self._strategy_eccentricity_warned |= warned

    @property
    def thermal_state(self):
        return dict(self._last_thermal)

    def calc_capacity(self, *args, **kwargs):
        return self.bearing.calc_capacity(*args, **kwargs)

    def calc_friction(self, *args, **kwargs):
        return self.bearing.calc_friction(*args, **kwargs)

    def save(self, *args, **kwargs):
        return self.bearing.save(*args, **kwargs)


class ThermalHydroBearing(NodimThermalHydroBearing):
    """Dimensional thermal-hydro bearing wrapper.

    The public API accepts dimensional film inputs and returns dimensional
    outputs by default.  The coupled pressure / thermal solve itself is still
    delegated to the nondimensional core inherited from
    :class:`NodimThermalHydroBearing`.
    """

    unit_system = "dimensional"

    # ------------------------------------------------------------------
    # Validation: accept dimensional inputs only
    # ------------------------------------------------------------------

    def _validate_inputs(self, bearing, cfg: ThermalConfig) -> None:
        if cfg.args_nodim:
            raise TypeError(
                "ThermalHydroBearing requires a dimensional ThermalConfig "
                "(args_nodim=False). Use NodimThermalHydroBearing for "
                "nondimensional inputs."
            )
        film_args = getattr(bearing.main_model, "args", {})
        if film_args.get("args_nodim", False):
            raise TypeError(
                "ThermalHydroBearing requires the wrapped bearing to use a "
                "dimensional film model. Use NodimThermalHydroBearing for "
                "nondimensional film models."
            )

    # ------------------------------------------------------------------
    # Pressure backend: convert dimensional film args to the nodim core model
    # ------------------------------------------------------------------

    def _ensure_pressure_backend(self):
        old_model = self.bearing.main_model
        if isinstance(old_model, NodimViscositySkfemNewtonFilm):
            return

        save_switch = getattr(old_model, "save_switch", {"p": False, "h": False})
        input_args = self._current_film_input_args(old_model)
        input_args["miu"] = float(self._miu0)
        input_args, nd_args = _transform_film_args(input_args)
        x_lim = nd_args["x_lim"]
        z_lim = nd_args["z_lim"]
        new_model = NodimViscositySkfemNewtonFilm(
            lambda_value=nd_args["lambda"],
            lambda0=nd_args["lambda0"],
            lr=nd_args["lr"],
            x0=x_lim[0],
            lx=x_lim[1] - x_lim[0],
            lz=z_lim[1] - z_lim[0],
            nx=nd_args["nx"],
            nz=nd_args["nz"],
            miu=input_args["miu"],
            c=input_args["c"],
            r=input_args["r"],
            l=input_args["l"],
            ps=input_args["ps"],
            rho=input_args["rho"],
            w=input_args["w"],
            dxt=input_args["dxt"],
            dyt=input_args["dyt"],
            vf=input_args["vf"],
            xct=nd_args["xct"],
            yct=nd_args["yct"],
            angle_unit="rad",
            input_args=input_args,
            mesh_type=old_model.args.get("mesh_type"),
            element_order=old_model.args.get("element_order"),
            triangle_diagonal=old_model.args.get("triangle_diagonal", "default"),
            reynold=old_model.args.get("reynold", True),
            error_set=getattr(old_model, "_error_set", 1e-7),
            damp=getattr(old_model, "_damp", 0.8),
            adaptive_damp=getattr(old_model, "_adaptive_damp_config", None),
            save_p=save_switch.get("p", False),
            save_h=save_switch.get("h", False),
            mesh=old_model.mesh,
            filmboundary=old_model.boundary,
            node_manager=old_model.node_manager,
            elem_manager=old_model.elem_manager,
            matrix_process=old_model.matrix_process,
        )
        new_model._results = [
            np.array(r, dtype=float).copy() for r in old_model.results
        ]

        self.bearing.main_model = new_model
        if hasattr(self.bearing, "_output"):
            self.bearing._output = FilmOutput(new_model)

    # ------------------------------------------------------------------
    # Viscosity sync: rebuild dim->nondim film args via film_args_trans
    # ------------------------------------------------------------------

    def _sync_reference_film_args(self):
        model = self.bearing.main_model
        input_args = dict(model._input_args)
        input_args["miu"] = float(self._miu0)
        input_args["dxt"] = float(model.args["dxt"])
        input_args["dyt"] = float(model.args["dyt"])

        _, nd_args = _transform_film_args(input_args)

        for k, v in input_args.items():
            model._input_args[k] = v
        for k, v in nd_args.items():
            model.args[k] = v
        lambda0 = float(model.args.get("lambda0", nd_args["lambda0"]))
        model.args["miu0"] = float(self._miu0)
        model.args["miu"] = float(self._miu0)
        model.args["lambda0"] = lambda0
        model.args["lambda"] = lambda0
        model.elem_manager.elems_args = model.args

    def _thermal_output_coordinates(self, thermal: dict, mesh_data: dict):
        grid = mesh_data["grid"]
        node_ix = mesh_data["node_ix"]
        node_iz = mesh_data["node_iz"]
        x_dim = np.asarray(grid["x_dim"], dtype=float)
        z_dim = np.asarray(grid["z_dim"], dtype=float)
        return x_dim[node_ix].copy(), z_dim[node_iz].copy()

    # ------------------------------------------------------------------
    # Default to dimensional output unless caller asks for nondim explicitly
    # ------------------------------------------------------------------

    def _solve_thermal_raw(
        self,
        *args,
        nodim: Optional[bool] = None,
        **kwargs,
    ):
        if nodim is None:
            nodim = False
        return super()._solve_thermal_raw(*args, nodim=nodim, **kwargs)
