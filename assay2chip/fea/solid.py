"""3D linear elasticity on a voxel domain: tensor-grid hexahedra, some of them removed.

    from assay2chip.fea.solid import Elastic, VoxelDomain, Loads, solve

    sol = solve(domain, Loads(group_pa=np.array([1000.0])))
    sol.max_abs_displacement_mm, sol.stress, sol.interface_map("lid")

WHY VOXELS. The chip is one fluidic layer at one etch depth between two flat sheets, so
the solid is a plan view extruded through three layers with the cavities taken out. A
tensor grid represents that exactly in z and to the grid in plan, and every face is axis
aligned, which makes "which cavity is behind this boundary face" a lookup rather than a
geometry problem. The CFD made the same choice for the same reason (foam/mesh.py).

UNITS. Millimetres, newtons and megapascals inside this module: E in MPa, lengths in mm,
so displacements come out in mm and stresses in MPa. Pressures are handed in as PASCALS
(the CFD's unit) and converted once, here.

ELEMENTS. Trilinear hexahedra (Hex1) by default. A thin lid in bending locks a little with
Hex1, so validate.py measures the error against Timoshenko beam theory and against Hex2
(triquadratic) on the same problem; the run reports which element it used.

WHAT IS AND IS NOT MODELLED. Small strain, linear elastic, isotropic, perfectly bonded
layers (the bond is checked afterwards from the interface stress, it is not a cohesive
law). No contact, no creep, no plasticity, no thermal strain. Each of those is named where
it matters by the analysis that reads this solution.
"""

from __future__ import annotations

import math
import time
from dataclasses import dataclass, field
from typing import Any, Sequence

import numpy as np
import scipy.sparse.linalg as spla
from skfem import (Basis, ElementHex1, ElementHex2, ElementVector, FacetBasis, LinearForm,
                   MeshHex, asm, condense)
from skfem.models.elasticity import lame_parameters, linear_elasticity

PA_TO_MPA = 1e-6
#: Above this many free unknowns the direct solver gives way to AMG-preconditioned CG.
DIRECT_MAX_DOFS = 30_000
COMPONENT = ("u^1", "u^2", "u^3")
FACES = ("xmin", "xmax", "ymin", "ymax", "zmin", "zmax")


class SolidError(ValueError):
    """The domain cannot be solved as given."""


@dataclass(frozen=True)
class Elastic:
    """An isotropic linear-elastic material, at the temperature it was looked up for."""

    name: str
    e_mpa: float
    nu: float
    temp_c: float | None = None
    source: str = ""

    def __post_init__(self) -> None:
        if not (self.e_mpa > 0 and -1.0 < self.nu < 0.5):
            raise SolidError(f"{self.name}: E={self.e_mpa} MPa, nu={self.nu} is not a "
                             f"valid isotropic material")

    @property
    def lame(self) -> tuple[float, float]:
        return lame_parameters(self.e_mpa, self.nu)

    @property
    def shear_modulus_mpa(self) -> float:
        return self.e_mpa / (2.0 * (1.0 + self.nu))


@dataclass
class VoxelDomain:
    """Grid lines, which cells are solid, and what fills the cells that are not.

    `group[i, j, k]` names what is in a REMOVED cell: an index into `groups` (a cavity or a
    port bore, loaded by that group's pressure) or -1 (an opening that carries no load).
    It is ignored where the cell is solid.
    """

    x: np.ndarray
    y: np.ndarray
    z: np.ndarray
    solid: np.ndarray
    material: np.ndarray
    props: list[Elastic]
    group: np.ndarray
    groups: list[str]
    #: Box face -> fixed displacement components (0, 1, 2) on every node of that face.
    supports: dict[str, tuple[int, ...]] = field(default_factory=dict)
    #: (point, components): the vertex nearest `point` on the zmin face gets them fixed.
    pins: list[tuple[tuple[float, float, float], tuple[int, ...]]] = field(default_factory=list)
    #: Named horizontal planes, by z-line index, where interface stresses are wanted.
    interfaces: dict[str, int] = field(default_factory=dict)
    #: Interface name -> (nx, ny) plan cells where that interface is DEBONDED: the faces
    #: between the cell below and the cell above are free surfaces (a crack), loaded by
    #: the pressure of `crack_groups[name]`, because fluid fills a delamination.
    cracks: dict[str, np.ndarray] = field(default_factory=dict)
    crack_groups: dict[str, int] = field(default_factory=dict)
    meta: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for name in ("x", "y", "z"):
            lines = np.asarray(getattr(self, name), dtype=float)
            if lines.ndim != 1 or lines.size < 2 or np.any(np.diff(lines) <= 0):
                raise SolidError(f"{name} grid lines must be strictly increasing")
            setattr(self, name, lines)
        shape = self.shape
        for name in ("solid", "material", "group"):
            arr = np.asarray(getattr(self, name))
            if arr.shape != shape:
                raise SolidError(f"{name} has shape {arr.shape}, grid has {shape}")
            setattr(self, name, arr)
        if not self.solid.any():
            raise SolidError("no solid cell at all")
        used = np.unique(self.material[self.solid])
        if used.min() < 0 or used.max() >= len(self.props):
            raise SolidError("a solid cell names a material that is not in props")

    @property
    def shape(self) -> tuple[int, int, int]:
        return (self.x.size - 1, self.y.size - 1, self.z.size - 1)

    @property
    def centres(self) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
        return ((self.x[1:] + self.x[:-1]) / 2, (self.y[1:] + self.y[:-1]) / 2,
                (self.z[1:] + self.z[:-1]) / 2)

    @property
    def n_solid_cells(self) -> int:
        return int(self.solid.sum())


@dataclass
class Loads:
    """Pressures on a domain. All in pascals, all compressive-positive like a gauge."""

    #: One gauge pressure per entry of `domain.groups`, on every face of that cavity.
    group_pa: np.ndarray
    #: A platen pressing down on the top face (bonding). Pascals.
    top_pa: float = 0.0
    #: (nx, ny) where the platen touches; default everywhere the top cell is solid.
    top_region: np.ndarray | None = None
    #: A RIGID platen instead: the top face is moved down by this much (mm, positive
    #: down) and the force it takes is reported. Exclusive with `top_pa`.
    top_uz_mm: float | None = None
    note: str = ""


def _line_index(lines: np.ndarray, values: np.ndarray, what: str) -> np.ndarray:
    """Index of the grid line each value sits on (values are vertex coordinates)."""
    idx = np.clip(np.searchsorted(lines, values - 1e-9), 0, lines.size - 1)
    off = np.abs(lines[idx] - values)
    if off.size and off.max() > 1e-7 * max(1.0, abs(lines[-1])):
        raise SolidError(f"a vertex {what} coordinate is not on a grid line")
    return idx


def _cell_index(lines: np.ndarray, values: np.ndarray) -> np.ndarray:
    """Index of the cell each value falls in; -1 below the grid, n above it."""
    return np.searchsorted(lines, values, side="right") - 1


@dataclass
class Solution:
    """A solved domain. Displacements in mm, stresses in MPa."""

    domain: VoxelDomain
    mesh: Any
    element: str
    u: np.ndarray                 # (3, n_vertices)
    vertex_ijk: np.ndarray        # (3, n_vertices) grid-line indices
    elem_ijk: np.ndarray          # (3, n_elements) cell indices
    stress: np.ndarray            # (6, n_elements): xx yy zz yz xz xy, element average
    applied_n: np.ndarray         # net applied force, N, (3,)
    applied_abs_n: np.ndarray     # total magnitude of the applied nodal forces, N, (3,)
    reaction_n: np.ndarray        # net support reaction, N, (3,)
    loaded_area_mm2: float
    #: Rigid-platen solves only: the platen's downward force (N) and its contact area.
    platen_force_n: float = 0.0
    platen_area_mm2: float = 0.0
    n_dofs: int = 0
    n_free: int = 0
    solver: str = ""
    seconds: float = 0.0
    residual: float = 0.0
    #: f . u in N mm: twice the strain energy, the quantity a compliance method differences.
    work_nmm: float = 0.0

    # -- whole-field summaries ------------------------------------------------------

    @property
    def von_mises(self) -> np.ndarray:
        s = self.stress
        return np.sqrt(0.5 * ((s[0] - s[1]) ** 2 + (s[1] - s[2]) ** 2 + (s[2] - s[0]) ** 2)
                       + 3.0 * (s[3] ** 2 + s[4] ** 2 + s[5] ** 2))

    @property
    def max_principal(self) -> np.ndarray:
        s = self.stress
        tensors = np.empty((s.shape[1], 3, 3))
        tensors[:, 0, 0], tensors[:, 1, 1], tensors[:, 2, 2] = s[0], s[1], s[2]
        tensors[:, 1, 2] = tensors[:, 2, 1] = s[3]
        tensors[:, 0, 2] = tensors[:, 2, 0] = s[4]
        tensors[:, 0, 1] = tensors[:, 1, 0] = s[5]
        return np.linalg.eigvalsh(tensors)[:, -1]

    @property
    def max_abs_displacement_mm(self) -> float:
        return float(np.abs(self.u).max()) if self.u.size else 0.0

    @property
    def equilibrium_error(self) -> float:
        """|applied + reaction| / total applied load: the solve's own force balance.

        Scaled by the total magnitude of the applied nodal forces, not their net: a sealed
        pressurised cavity loads the body with forces that cancel, so the net is ~0.
        """
        scale = max(float(np.linalg.norm(self.applied_n)),
                    float(np.linalg.norm(self.applied_abs_n)), 1e-30)
        return float(np.linalg.norm(self.applied_n + self.reaction_n) / scale)

    # -- gridded views ----------------------------------------------------------------

    def vertex_grid(self, component: int) -> np.ndarray:
        """Displacement component on the (nx+1, ny+1, nz+1) vertex grid; NaN off-mesh."""
        d = self.domain
        out = np.full((d.x.size, d.y.size, d.z.size), np.nan)
        i, j, k = self.vertex_ijk
        out[i, j, k] = self.u[component]
        return out

    def cell_grid(self, values: np.ndarray) -> np.ndarray:
        """Per-element values on the (nx, ny, nz) cell grid; NaN where a cell is removed."""
        out = np.full(self.domain.shape, np.nan)
        i, j, k = self.elem_ijk
        out[i, j, k] = values
        return out

    def interface_map(self, name: str, component: str = "zz") -> np.ndarray:
        """A stress component on a named horizontal interface, (nx, ny).

        The average of the element just below and the element just above the plane,
        NaN where either is missing (the plane is not a bonded surface there).
        """
        if name not in self.domain.interfaces:
            raise SolidError(f"no interface called {name!r}")
        k = self.domain.interfaces[name]
        comp = {"xx": 0, "yy": 1, "zz": 2, "yz": 3, "xz": 4, "xy": 5}
        if component == "shear":
            below = np.hypot(self.cell_grid(self.stress[3])[:, :, k - 1],
                             self.cell_grid(self.stress[4])[:, :, k - 1])
            above = np.hypot(self.cell_grid(self.stress[3])[:, :, k],
                             self.cell_grid(self.stress[4])[:, :, k])
        else:
            grid = self.cell_grid(self.stress[comp[component]])
            below, above = grid[:, :, k - 1], grid[:, :, k]
        return 0.5 * (below + above)

    def gap_change_mm(self, k_floor: int, k_ceiling: int) -> np.ndarray:
        """How much the cavity between two z lines opens, per plan cell (nx, ny), in mm.

        Ceiling minus floor vertical displacement, averaged over each cell's four corners.
        Positive opens the cavity, negative closes it. NaN where a corner is off-mesh.
        """
        uz = self.vertex_grid(2)
        top, bot = uz[:, :, k_ceiling], uz[:, :, k_floor]
        gap = top - bot
        return 0.25 * (gap[:-1, :-1] + gap[1:, :-1] + gap[:-1, 1:] + gap[1:, 1:])


def _boundary_faces(mesh: MeshHex, domain: VoxelDomain, centroid: np.ndarray
                    ) -> tuple[np.ndarray, np.ndarray, np.ndarray, np.ndarray]:
    """Every boundary facet with its axis, its outward sign and what lies beyond it.

    Returns (facets, axis, sign, beyond) where `beyond` is the flat index of the removed
    cell across the face, or -(1 + face number) when the face is on the box boundary.
    """
    facets = mesh.boundary_facets()
    pts = mesh.p[:, mesh.facets[:, facets]]                    # (3, 4, nf)
    fc = pts.mean(axis=1)
    spread = pts.max(axis=1) - pts.min(axis=1)
    axis = np.argmin(spread, axis=0)                           # the coordinate held fixed
    elem = mesh.f2t[0, facets]
    rows = np.arange(facets.size)
    sign = np.sign(fc[axis, rows] - centroid[axis, elem]).astype(int)
    probe = fc.copy()
    step = 1e-6 * max(1.0, float(abs(domain.z[-1]) + abs(domain.x[-1]) + abs(domain.y[-1])))
    probe[axis, rows] += sign * step
    i = _cell_index(domain.x, probe[0])
    j = _cell_index(domain.y, probe[1])
    k = _cell_index(domain.z, probe[2])
    nx, ny, nz = domain.shape
    outside = (i < 0) | (i >= nx) | (j < 0) | (j >= ny) | (k < 0) | (k >= nz)
    beyond = np.where(outside, 0, np.ravel_multi_index(
        (np.clip(i, 0, nx - 1), np.clip(j, 0, ny - 1), np.clip(k, 0, nz - 1)), (nx, ny, nz)))
    face_no = 2 * axis + (sign > 0)                            # xmin=0 xmax=1 ... zmax=5
    beyond = np.where(outside, -(1 + face_no), beyond)
    return facets, axis, sign, beyond


_BRICK_CACHE: dict[str, Any] = {}


def _brick_basis_matrices(order_pattern: np.ndarray, comp: np.ndarray
                          ) -> tuple[np.ndarray, np.ndarray]:
    """H_lam, H_mu: (9, n*n) matrices such that a trilinear brick of sides (l1, l2, l3)
    has stiffness  sum_ij  l1 l2 l3 / (l_i l_j) * (lam H_lam[ij] + mu H_mu[ij]).

    `order_pattern` (n_local, 3) gives each local DOF's corner on the unit cube (0 or 1 per
    axis) and `comp` its displacement component, both read off skfem's own numbering so
    the result drops straight into `basis.element_dofs`.
    """
    g = np.array([0.5 - 0.5 / np.sqrt(3.0), 0.5 + 0.5 / np.sqrt(3.0)])
    pts = np.array([[a, b, c] for a in g for b in g for c in g])     # 8 Gauss points
    w = 1.0 / 8.0
    n = order_pattern.shape[0]
    d_lam = np.zeros((6, 6))
    d_lam[:3, :3] = 1.0
    d_mu = np.diag([2.0, 2.0, 2.0, 1.0, 1.0, 1.0])
    h_lam = np.zeros((3, 3, n, n))
    h_mu = np.zeros((3, 3, n, n))
    for xi in pts:
        # dN/dxi_i for each local DOF's vertex
        dn = np.zeros((n, 3))
        for d in range(n):
            pat = order_pattern[d]
            f = [xi[k] if pat[k] else 1.0 - xi[k] for k in range(3)]
            df = [1.0 if pat[k] else -1.0 for k in range(3)]
            dn[d] = [df[0] * f[1] * f[2], f[0] * df[1] * f[2], f[0] * f[1] * df[2]]
        bmat = np.zeros((3, 6, n))                     # B for derivative direction i
        for d in range(n):
            c = comp[d]
            for i in range(3):
                v = dn[d, i]
                if i == c:
                    bmat[i, c, d] += v                  # normal strain e_cc
                # engineering shears: rows 3 yz, 4 xz, 5 xy
                pair = {(1, 2): 3, (2, 1): 3, (0, 2): 4, (2, 0): 4, (0, 1): 5, (1, 0): 5}
                if (c, i) in pair:
                    bmat[i, pair[(c, i)], d] += v
        for i in range(3):
            for j in range(3):
                h_lam[i, j] += w * bmat[i].T @ d_lam @ bmat[j]
                h_mu[i, j] += w * bmat[i].T @ d_mu @ bmat[j]
    return h_lam.reshape(9, n * n), h_mu.reshape(9, n * n)


def _assemble_bricks(mesh: MeshHex, ijk: np.ndarray, domain: VoxelDomain, elem: Any,
                     order: int, basis: Basis, mat_of: np.ndarray):
    """Global stiffness of a mesh of trilinear bricks, every element matrix at once.

    Every element of a tensor grid is a brick with the same local vertex order, so its
    stiffness is a fixed combination of nine constant matrices weighted by its side
    lengths and Lame constants (`_brick_basis_matrices`). Exact for Hex1 on bricks;
    tests/test_fea_solid.py checks it against skfem's own assembly.
    """
    import scipy.sparse as sp

    if not isinstance(elem.elem, ElementHex1):
        raise SolidError("the brick assembly is for trilinear (hex1) elements only")
    edofs = basis.element_dofs                                   # (24, nel)
    n_loc = edofs.shape[0]
    # local DOF -> (corner on the unit brick, component), from the first element
    e0 = 0
    corner = mesh.p[:, mesh.t[:, e0]]
    lo, hi = corner.min(axis=1), corner.max(axis=1)
    all_dofs = basis.get_dofs(elements=np.array([e0]))
    comp_of = {}
    for c in range(3):
        for dof in all_dofs.all(COMPONENT[c]):
            comp_of[int(dof)] = c
    local = edofs[:, e0]
    pattern = np.round((basis.doflocs[:, local] - lo[:, None]) / (hi - lo)[:, None]).T
    comp = np.array([comp_of[int(dof)] for dof in local])
    key = repr((pattern.astype(int).tolist(), comp.tolist()))
    if key not in _BRICK_CACHE:
        _BRICK_CACHE[key] = _brick_basis_matrices(pattern.astype(int), comp)
    h_lam, h_mu = _BRICK_CACHE[key]

    lengths = np.vstack([np.diff(domain.x)[ijk[0]], np.diff(domain.y)[ijk[1]],
                         np.diff(domain.z)[ijk[2]]])             # (3, nel)
    vol = lengths.prod(axis=0)
    coeff = np.empty((lengths.shape[1], 9))
    for i in range(3):
        for j in range(3):
            coeff[:, 3 * i + j] = vol / (lengths[i] * lengths[j])
    lam = np.array([p.lame[0] for p in domain.props])[mat_of]
    mu = np.array([p.lame[1] for p in domain.props])[mat_of]
    ke = (coeff * lam[:, None]) @ h_lam + (coeff * mu[:, None]) @ h_mu   # (nel, 576)
    rows = np.repeat(edofs, n_loc, axis=0).T.ravel()                     # (nel*576,)
    cols = np.tile(edofs, (n_loc, 1)).T.ravel()
    k = sp.coo_matrix((ke.ravel(), (rows.astype(np.int64), cols.astype(np.int64))),
                      shape=(basis.N, basis.N)).tocsr()
    k.sum_duplicates()
    return k


def _split_cracks(mesh: MeshHex, vijk: np.ndarray, ijk: np.ndarray, domain: VoxelDomain
                  ) -> tuple[MeshHex, np.ndarray, dict[str, np.ndarray]]:
    """Debond the requested interface cells by giving the elements ABOVE the plane their
    own copy of every vertex that no intact bond holds together.

    A vertex on the plane is split when it touches a cracked cell and no bonded, uncracked
    cell: the crack front (vertices that still touch an intact bond) stays shared, so the
    crack ends exactly at the edge of the cracked region.
    """
    t = mesh.t.copy()
    p = mesh.p
    new_points: list[np.ndarray] = []
    new_ijk: list[np.ndarray] = []
    n_vert = p.shape[1]
    cells_out: dict[str, np.ndarray] = {}
    for name, region in domain.cracks.items():
        if name not in domain.interfaces:
            raise SolidError(f"crack on unknown interface {name!r}")
        k = domain.interfaces[name]
        if k <= 0 or k >= domain.z.size - 1:
            raise SolidError(f"interface {name!r} is on the boundary of the domain")
        region = np.asarray(region, dtype=bool)
        bonded = domain.solid[:, :, k - 1] & domain.solid[:, :, k]
        cracked = bonded & region
        intact = bonded & ~region
        cells_out[name] = cracked
        pad_c = np.pad(cracked, 1)
        pad_i = np.pad(intact, 1)
        adj_c = pad_c[:-1, :-1] | pad_c[1:, :-1] | pad_c[:-1, 1:] | pad_c[1:, 1:]
        adj_i = pad_i[:-1, :-1] | pad_i[1:, :-1] | pad_i[:-1, 1:] | pad_i[1:, 1:]
        split = adj_c & ~adj_i                                  # (nx+1, ny+1)
        on_plane = vijk[2] == k
        to_split = np.nonzero(on_plane & split[np.minimum(vijk[0], split.shape[0] - 1),
                                               np.minimum(vijk[1], split.shape[1] - 1)])[0]
        if to_split.size == 0:
            continue
        dup = {int(v): n_vert + len(new_points) + n for n, v in enumerate(to_split)}
        new_points.extend(p[:, to_split].T)
        new_ijk.extend(vijk[:, to_split].T)
        upper = np.nonzero(ijk[2] == k)[0]
        sub = t[:, upper]
        remap = np.vectorize(lambda v: dup.get(int(v), int(v)))(sub)
        t[:, upper] = remap
        n_vert_now = n_vert + len(new_points)
        assert n_vert_now == p.shape[1] + len(new_points)
    if not new_points:
        return mesh, vijk, cells_out
    p2 = np.hstack([p, np.array(new_points).T])
    vijk2 = np.hstack([vijk, np.array(new_ijk).T])
    return MeshHex(p2, t), vijk2, cells_out


def _rigid_body_modes(points: np.ndarray, comp: np.ndarray) -> np.ndarray:
    """The six rigid-body modes evaluated on DOFs with locations `points` (3, N)."""
    x, y, z = points
    n = points.shape[1]
    b = np.zeros((n, 6))
    for c in range(3):
        b[comp == c, c] = 1.0
    # rotations about x, y, z
    b[comp == 1, 3], b[comp == 2, 3] = -z[comp == 1], y[comp == 2]
    b[comp == 0, 4], b[comp == 2, 4] = z[comp == 0], -x[comp == 2]
    b[comp == 0, 5], b[comp == 1, 5] = -y[comp == 0], x[comp == 1]
    return b


def solve(domain: VoxelDomain, loads: Loads, *, element: str = "hex1",
          tol: float = 1e-9, direct_max: int = DIRECT_MAX_DOFS, fast: bool = True) -> Solution:
    """Assemble, constrain, load and solve one domain. Raises SolidError if it cannot.

    `fast` assembles the stiffness from one element matrix per distinct brick size and
    material (every cell of a tensor grid is a brick), which is exact and several times
    quicker than integrating every element; `fast=False` is the plain skfem assembly that
    tests/test_fea_solid.py checks it against.
    """
    t0 = time.monotonic()
    group_pa = np.asarray(loads.group_pa, dtype=float)
    if group_pa.shape != (len(domain.groups),):
        raise SolidError(f"{group_pa.size} pressures for {len(domain.groups)} groups")

    mesh = MeshHex.init_tensor(domain.x, domain.y, domain.z)
    cent = mesh.p[:, mesh.t].mean(axis=1)
    ijk = np.vstack([_cell_index(domain.x, cent[0]), _cell_index(domain.y, cent[1]),
                     _cell_index(domain.z, cent[2])])
    keep = domain.solid[ijk[0], ijk[1], ijk[2]]
    if not keep.all():
        mesh = mesh.remove_elements(np.nonzero(~keep)[0])
        cent = mesh.p[:, mesh.t].mean(axis=1)
        ijk = np.vstack([_cell_index(domain.x, cent[0]), _cell_index(domain.y, cent[1]),
                         _cell_index(domain.z, cent[2])])
    vijk = np.vstack([_line_index(domain.x, mesh.p[0], "x"),
                      _line_index(domain.y, mesh.p[1], "y"),
                      _line_index(domain.z, mesh.p[2], "z")])
    crack_cells: dict[str, np.ndarray] = {}
    if domain.cracks:
        mesh, vijk, crack_cells = _split_cracks(mesh, vijk, ijk, domain)

    # Gauss order: 2 points per direction integrate a trilinear brick's stiffness exactly,
    # 3 points a triquadratic one. skfem's default for these elements is 4 per direction
    # (64 points a brick), which is exact too but five times slower to assemble.
    if element == "hex1":
        elem, order = ElementVector(ElementHex1()), 3
    elif element == "hex2":
        elem, order = ElementVector(ElementHex2()), 5
    else:
        raise SolidError(f"unknown element {element!r} (hex1 | hex2)")
    basis = Basis(mesh, elem, intorder=order)
    mat_of = domain.material[ijk[0], ijk[1], ijk[2]]

    # -- stiffness ---------------------------------------------------------------------
    if fast and element == "hex1":
        stiffness = _assemble_bricks(mesh, ijk, domain, elem, order, basis, mat_of)
    else:
        stiffness = None
        for mi in np.unique(mat_of):
            lam, mu = domain.props[int(mi)].lame
            sub = Basis(mesh, elem, elements=np.nonzero(mat_of == mi)[0], intorder=order)
            part = asm(linear_elasticity(lam, mu), sub)
            stiffness = part if stiffness is None else stiffness + part

    # -- loads on boundary faces ----------------------------------------------------------
    facets, axis, sign, beyond = _boundary_faces(mesh, domain, cent)
    nx, ny, _ = domain.shape
    p_face = np.zeros(facets.size)                              # MPa, compressive
    inside = beyond >= 0
    if inside.any():
        g = domain.group.ravel()[beyond[inside]].copy()
        solid_beyond = domain.solid.ravel()[beyond[inside]]
        g[solid_beyond] = -1
        if crack_cells:
            # a boundary face with SOLID beyond it is a crack face: load it if it lies on
            # a cracked interface cell
            rows = np.nonzero(inside)[0][solid_beyond]
            if rows.size:
                fcc = mesh.p[:, mesh.facets[:, facets[rows]]].mean(axis=1)
                ci = np.clip(_cell_index(domain.x, fcc[0]), 0, nx - 1)
                cj = np.clip(_cell_index(domain.y, fcc[1]), 0, ny - 1)
                for name, cells in crack_cells.items():
                    zk = domain.z[domain.interfaces[name]]
                    on = (axis[rows] == 2) & np.isclose(fcc[2], zk) & cells[ci, cj]
                    sub = np.nonzero(solid_beyond)[0][on]
                    g[sub] = domain.crack_groups.get(name, -1)
        loaded = g >= 0
        vals = np.zeros(g.size)
        vals[loaded] = group_pa[g[loaded]] * PA_TO_MPA
        p_face[inside] = vals
    if loads.top_pa:
        top = beyond == -(1 + FACES.index("zmax"))
        if loads.top_region is not None:
            fc = mesh.p[:, mesh.facets[:, facets[top]]].mean(axis=1)
            ti = np.clip(_cell_index(domain.x, fc[0]), 0, nx - 1)
            tj = np.clip(_cell_index(domain.y, fc[1]), 0, ny - 1)
            region = np.asarray(loads.top_region, dtype=bool)[ti, tj]
            idx = np.nonzero(top)[0][region]
        else:
            idx = np.nonzero(top)[0]
        p_face[idx] += loads.top_pa * PA_TO_MPA

    force = np.zeros(basis.N)
    loaded_area = 0.0
    hit = np.nonzero(p_face != 0.0)[0]
    if hit.size:
        fb = FacetBasis(mesh, elem, facets=facets[hit], intorder=order)
        nq = fb.normals.shape[-1]

        @LinearForm
        def traction(v, w):
            return -w.pf * (w.n[0] * v[0] + w.n[1] * v[1] + w.n[2] * v[2])

        force = asm(traction, fb, pf=np.repeat(p_face[hit][:, None], nq, axis=1))
        pts = mesh.p[:, mesh.facets[:, facets[hit]]]
        span = pts.max(axis=1) - pts.min(axis=1)
        span[axis[hit], np.arange(hit.size)] = 1.0
        loaded_area = float(np.prod(span, axis=0).sum())

    # -- supports -----------------------------------------------------------------------
    fixed: list[np.ndarray] = []
    for face, comps in domain.supports.items():
        if face not in FACES:
            raise SolidError(f"unknown support face {face!r}")
        sel = facets[beyond == -(1 + FACES.index(face))]
        if sel.size == 0:
            continue
        dofs = basis.get_dofs(facets=sel)
        fixed += [dofs.all(COMPONENT[c]) for c in comps]
    bottom = vijk[2] == 0
    for point, comps in domain.pins:
        cand = np.nonzero(bottom)[0] if bottom.any() else np.arange(mesh.p.shape[1])
        d2 = ((mesh.p[:, cand] - np.asarray(point, dtype=float)[:, None]) ** 2).sum(axis=0)
        v = cand[int(np.argmin(d2))]
        fixed += [np.array([basis.nodal_dofs[c, v]]) for c in comps]
    platen = np.zeros(0, dtype=np.int64)
    platen_area = 0.0
    if loads.top_uz_mm is not None:
        if loads.top_pa:
            raise SolidError("a platen is either pressure- or displacement-controlled")
        top = facets[beyond == -(1 + FACES.index("zmax"))]
        if loads.top_region is not None:
            fc = mesh.p[:, mesh.facets[:, top]].mean(axis=1)
            ti = np.clip(_cell_index(domain.x, fc[0]), 0, nx - 1)
            tj = np.clip(_cell_index(domain.y, fc[1]), 0, ny - 1)
            top = top[np.asarray(loads.top_region, dtype=bool)[ti, tj]]
        if top.size == 0:
            raise SolidError("the rigid platen touches no face")
        platen = basis.get_dofs(facets=top).all(COMPONENT[2])
        pts = mesh.p[:, mesh.facets[:, top]]
        platen_area = float(((pts[0].max(axis=0) - pts[0].min(axis=0)) *
                             (pts[1].max(axis=0) - pts[1].min(axis=0))).sum())
        fixed.append(platen)
    if not fixed:
        raise SolidError("no support at all: the stiffness matrix is singular")
    fixed_dofs = np.unique(np.concatenate(fixed))
    prescribed = np.zeros(basis.N)
    if platen.size:
        prescribed[platen] = -float(loads.top_uz_mm)

    # -- solve --------------------------------------------------------------------------
    all_dofs = basis.get_dofs(elements=np.arange(mesh.nelements))
    comp = np.zeros(basis.N, dtype=int)
    for c in range(3):
        comp[all_dofs.all(COMPONENT[c])] = c
    a_free, b_free, x_full, free = condense(stiffness, force, x=prescribed, D=fixed_dofs)
    n_free = int(free.size)
    if n_free == 0:
        raise SolidError("every degree of freedom is fixed")
    if n_free <= direct_max:
        sol_free = spla.spsolve(a_free.tocsc(), b_free)
        how = f"direct (SuperLU), {n_free} unknowns"
    else:
        import pyamg  # imported lazily: only big problems need it
        modes = _rigid_body_modes(basis.doflocs[:, free], comp[free])
        # A small coarse level solved by sparse LU: pyamg's default pseudo-inverse on a
        # coarse level of thousands of unknowns costs more than the whole CG.
        ml = pyamg.smoothed_aggregation_solver(a_free.tocsr(), B=modes, max_coarse=500,
                                               coarse_solver="splu", max_levels=10)
        residuals: list[float] = []
        sol_free = ml.solve(b_free, tol=tol, accel="cg", maxiter=3000, residuals=residuals)
        how = (f"AMG-preconditioned CG, {n_free} unknowns, {len(ml.levels)} levels, "
               f"{len(residuals)} iterations")
    u_full = x_full.copy()
    u_full[free] = sol_free
    res_vec = a_free @ sol_free - b_free
    residual = float(np.linalg.norm(res_vec) / max(np.linalg.norm(b_free), 1e-300))
    if not np.isfinite(u_full).all():
        raise SolidError("the solve produced non-finite displacements")

    reaction = stiffness @ u_full - force
    applied = np.array([force[comp == c].sum() for c in range(3)])
    applied_abs = np.array([np.abs(force[comp == c]).sum() for c in range(3)])
    react = np.array([reaction[fixed_dofs][comp[fixed_dofs] == c].sum() for c in range(3)])
    platen_force = float(-reaction[platen].sum()) if platen.size else 0.0

    # -- element stresses ------------------------------------------------------------------
    grad = basis.interpolate(u_full).grad.mean(axis=-1)          # (3, 3, nel)
    eps = 0.5 * (grad + grad.transpose(1, 0, 2))
    lam_e = np.array([p.lame[0] for p in domain.props])[mat_of]
    mu_e = np.array([p.lame[1] for p in domain.props])[mat_of]
    tr = eps[0, 0] + eps[1, 1] + eps[2, 2]
    stress = np.vstack([lam_e * tr + 2 * mu_e * eps[0, 0], lam_e * tr + 2 * mu_e * eps[1, 1],
                        lam_e * tr + 2 * mu_e * eps[2, 2], 2 * mu_e * eps[1, 2],
                        2 * mu_e * eps[0, 2], 2 * mu_e * eps[0, 1]])

    u_vertex = np.vstack([u_full[basis.nodal_dofs[c]] for c in range(3)])
    return Solution(domain=domain, mesh=mesh, element=element, u=u_vertex, vertex_ijk=vijk,
                    elem_ijk=ijk, stress=stress, applied_n=applied, applied_abs_n=applied_abs,
                    reaction_n=react,
                    loaded_area_mm2=loaded_area, platen_force_n=platen_force,
                    platen_area_mm2=platen_area, n_dofs=int(basis.N), n_free=n_free,
                    solver=how, seconds=time.monotonic() - t0, residual=residual,
                    work_nmm=float(force @ u_full))


# --- grid generation -------------------------------------------------------------------

def axis_lines(lo: float, hi: float, h_coarse: float, h_fine: float = 0.0,
               refine_at: Sequence[float] = (), band: float = 0.0,
               growth: float = 1.3, snap: Sequence[float] = ()) -> np.ndarray:
    """Grid lines from lo to hi: `h_fine` within `band` of every refine point, growing by
    `growth` per cell to `h_coarse` away from them. Every refine point and every snap point
    inside (lo, hi) is itself a grid line, so a feature edge is never smeared across a cell.
    """
    if hi <= lo:
        raise SolidError(f"empty axis [{lo}, {hi}]")
    h_fine = h_fine or h_coarse
    if h_fine > h_coarse:
        h_fine = h_coarse
    refine = np.array([r for r in refine_at if lo - band <= r <= hi + band], dtype=float)

    def size(x: float) -> float:
        if refine.size == 0:
            return h_coarse
        d = float(np.min(np.abs(refine - x)))
        if d <= band:
            return h_fine
        # geometric growth away from the band: cell n has size h_fine * growth**n and the
        # distance covered after n cells is h_fine * (growth**n - 1) / (growth - 1)
        n = math.log(1.0 + (d - band) * (growth - 1.0) / h_fine) / math.log(growth)
        return min(h_coarse, h_fine * growth ** n)

    breaks = sorted({lo, hi, *[float(r) for r in refine_at if lo < r < hi],
                     *[float(s) for s in snap if lo < s < hi]})
    lines = [breaks[0]]
    for a, b in zip(breaks[:-1], breaks[1:]):
        if b - a < 1e-9:
            continue
        steps, x = [], a
        while x < b - 1e-12:
            h = size(x + 0.5 * min(size(x), b - x))
            steps.append(h)
            x += h
        steps = np.array(steps)
        n = steps.size
        # rescale so the segment ends exactly on b, keeping the size profile
        pos = a + (b - a) * np.cumsum(steps) / steps.sum()
        if n >= 2 and (pos[0] - a) < 0.2 * steps[0]:
            pos = pos[1:]
        lines.extend(pos.tolist())
        lines[-1] = b
    out = np.unique(np.round(np.array(lines), 12))
    return out
