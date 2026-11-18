"""Will the bond hold? The coupled stress-and-energy criterion, because nothing simpler works.

A bond strength is a STRESS and a channel pressure is a PRESSURE. Lid bending loads the
bond hardest at the edge of each cavity, where the bonded interface ends at a re-entrant
corner. Two things follow, and the convergence study in validate.py shows both on our own
chips:

  * The peel stress there is SINGULAR (about r^-0.46 for a 270 degree corner in one
    material): its peak grows without limit as the mesh is refined, so "peak stress >
    pull-off strength" is not an answer, and an averaged stress needs a length nobody
    has measured for our bond.
  * The edge is a CORNER, not a crack. The energy released by debonding a ring of width
    da around it goes to ZERO as da -> 0 (as da^0.09), so "G > fracture energy" needs an
    assumed initial flaw size, which is the same unknown in another form.

The coupled criterion (Leguillon, Eur J Mech A/Solids 2002, doi:10.1016/S0997-7538(01)01184-6)
removes the free length. A debond of length da forms only when BOTH hold:

    stress:  the peel stress exceeds the bond's tensile strength all along [0, da]
    energy:  the energy released by debonding da exceeds the fracture energy, over da

The stress condition is easiest for SHORT da, the energy condition for LONG da, so there is
one lowest pressure at which some da satisfies both. That pressure is the predicted burst,
and the da at which it happens is part of the answer. It needs exactly the two numbers
contracts/materials.json holds: a pull-off strength and a crack-opening fracture energy.

Both conditions scale exactly with pressure for a linear-elastic chip (stress linearly,
energy quadratically), so solves at one reference pressure give the burst for any pressure
field of the same shape. validate.py checks the whole criterion against the only published
thermal-fusion burst series we found (contracts/materials.json pmma.bonding.burst_tests).
"""

from __future__ import annotations

from dataclasses import dataclass, field, replace
from typing import Any

import numpy as np
from .solid import Loads, Solution, SolidError, VoxelDomain, solve

J_PER_M2_PER_N_PER_MM = 1000.0
#: The WEAK-BOND fracture energy, J/m2. Not a contract number: it is what the only
#: published thermal-fusion burst series (Dathathreya 2016, PMMA lids bonded at 1.7-15.5
#: kPa) implies through this model, checked by validate.py. Uba 2015 measured 1.4 J/m2
#: for a COC bond that delaminated on filling, the same order. The crack-opening values in
#: contracts/materials.json (10-19 J/m2) are for well-pressed bonds and OVERPREDICT that
#: burst series 4-10x, so verdicts use this floor and report the literature value beside it.
WEAK_BOND_GC_J_M2 = 1.0
#: Longest debond considered, mm; the grid's own rows of cells set the lengths tried.
DEFAULT_MAX_DEBOND_MM = 1.0


# --- where the cavity is ------------------------------------------------------------------

def _cavity_layer(domain: VoxelDomain, interface: str) -> int:
    """The z cell holding the cavity next to a bonded interface: the lid is bonded ON TOP
    of the fluidic layer (cavity in the cell below the plane), the base UNDER it (cavity in
    the cell above)."""
    k = domain.interfaces[interface]
    if interface == "lid":
        return k - 1
    if interface == "base":
        return k
    below = int((~domain.solid[:, :, k - 1]).sum())
    above = int((~domain.solid[:, :, k]).sum())
    return k - 1 if below >= above else k


def target_cavity(domain: VoxelDomain, interface: str, target: int | None) -> np.ndarray:
    """(nx, ny) cells of the target's cavity on the layer next to `interface`."""
    kc = _cavity_layer(domain, interface)
    open_cells = ~domain.solid[:, :, kc]
    if target is None:
        return open_cells & (domain.group[:, :, kc] >= 0)
    return open_cells & (domain.group[:, :, kc] == target)


@dataclass
class EdgeRows:
    """Bonded interface cells next to one edge of a cavity, ordered outward from it."""

    side: str                          # e.g. "ymin", or "all" for every edge at once
    cells: np.ndarray                  # (nx, ny) bool: every cell considered
    row_of: np.ndarray                 # (nx, ny) int: row number from the edge, -1 elsewhere
    row_far_mm: np.ndarray             # distance from the edge to each row's far side
    row_mid_mm: np.ndarray             # distance from the edge to each row's centre


def _cavity_box(domain: VoxelDomain, cav: np.ndarray) -> tuple[float, float, float, float]:
    ii, jj = np.nonzero(cav)
    return (float(domain.x[ii.min()]), float(domain.x[ii.max() + 1]),
            float(domain.y[jj.min()]), float(domain.y[jj.max() + 1]))


def edge_rows(domain: VoxelDomain, interface: str, target: int, side: str,
              max_mm: float = DEFAULT_MAX_DEBOND_MM, band: float = 0.4) -> EdgeRows:
    """Rows of bonded cells moving out from one side of the target's cavity.

    side = xmin | xmax | ymin | ymax takes the middle `band` of that side, where a clamped
    lid's edge moment peaks; side = all takes every bonded cell around the cavity, which is
    the right choice for a long channel modelled in plane strain.
    """
    k = domain.interfaces[interface]
    bonded = domain.solid[:, :, k - 1] & domain.solid[:, :, k]
    cav = target_cavity(domain, interface, target)
    if not cav.any():
        raise SolidError(f"cavity {target} not present next to the {interface} interface")
    x0, x1, y0, y1 = _cavity_box(domain, cav)
    nx, ny = cav.shape
    xl = np.broadcast_to(domain.x[:-1][:, None], (nx, ny))
    xh = np.broadcast_to(domain.x[1:][:, None], (nx, ny))
    yl = np.broadcast_to(domain.y[:-1][None, :], (nx, ny))
    yh = np.broadcast_to(domain.y[1:][None, :], (nx, ny))
    if side == "all":
        far = np.maximum.reduce([x0 - xl, xh - x1, y0 - yl, yh - y1])
        near = np.maximum.reduce([x0 - xh, xl - x1, y0 - yh, yl - y1])
        sel = bonded & (near >= -1e-12) & (far <= max_mm + 1e-9)
    else:
        xc, yc = 0.5 * (xl + xh), 0.5 * (yl + yh)
        mx, my = 0.5 * (x0 + x1), 0.5 * (y0 + y1)
        if side in ("ymin", "ymax"):
            along = np.abs(xc - mx) <= 0.5 * band * (x1 - x0)
            far = (y0 - yl) if side == "ymin" else (yh - y1)
            near = (y0 - yh) if side == "ymin" else (yl - y1)
        elif side in ("xmin", "xmax"):
            along = np.abs(yc - my) <= 0.5 * band * (y1 - y0)
            far = (x0 - xl) if side == "xmin" else (xh - x1)
            near = (x0 - xh) if side == "xmin" else (xl - x1)
        else:
            raise SolidError(f"unknown side {side!r}")
        sel = bonded & along & (near >= -1e-12) & (far <= max_mm + 1e-9)
    if not sel.any():
        raise SolidError(f"no bonded cells on side {side} of cavity {target}")
    # Rows by ADJACENCY, outward from the cavity: row 0 touches the cavity, row r+1
    # touches row r. A row therefore never jumps a gap (another cavity), and the grid's
    # own cells set the debond lengths exactly.
    from scipy import ndimage

    cross = ndimage.generate_binary_structure(2, 1)
    row_of = -np.ones(sel.shape, dtype=int)
    front = cav.copy()
    taken = cav.copy()
    far_list: list[float] = []
    mid_list: list[float] = []
    r = 0
    while True:
        ring = ndimage.binary_dilation(front, structure=cross) & sel & ~taken
        if not ring.any():
            break
        row_of[ring] = r
        far_list.append(float(np.mean(far[ring])))
        mid_list.append(float(np.mean(0.5 * (far[ring] + near[ring]))))
        taken |= ring
        front = ring
        r += 1
    if r == 0:
        raise SolidError(f"side {side} of cavity {target} has no bond against its edge")
    sel = row_of >= 0
    return EdgeRows(side, sel, row_of, np.array(far_list), np.array(mid_list))


def peel_profile(sol: Solution, interface: str, rows: EdgeRows) -> np.ndarray:
    """Mean interface peel stress (MPa) in each row, outward from the edge."""
    s = sol.interface_map(interface, "zz")
    out = np.empty(rows.row_far_mm.size)
    for r in range(out.size):
        cells = rows.row_of == r
        vals = s[cells]
        out[r] = float(np.nanmean(vals)) if np.isfinite(vals).any() else np.nan
    return out


def worst_side(sol: Solution, interface: str, target: int) -> str:
    """The side of the cavity whose first row carries the highest peel stress."""
    best, which = -np.inf, "ymin"
    for side in ("xmin", "xmax", "ymin", "ymax"):
        try:
            rows = edge_rows(sol.domain, interface, target, side, max_mm=1e-3 + float(
                max(np.diff(sol.domain.x).min(), np.diff(sol.domain.y).min())))
        except SolidError:
            continue
        prof = peel_profile(sol, interface, rows)
        if prof.size and np.isfinite(prof[0]) and prof[0] > best:
            best, which = float(prof[0]), side
    return which


# --- the criterion --------------------------------------------------------------------------

@dataclass
class CoupledResult:
    """The coupled criterion's answer for one cavity edge, at a reference pressure."""

    interface: str
    side: str
    reference_pa: float
    strength_kpa: float
    fracture_energy_j_m2: float
    debond_mm: list[float]            # debond lengths whose energy was solved, ascending
    peel_min_per_pa: list[float]      # min peel stress over [0, da], MPa per Pa
    g_per_pa2: list[float]            # incremental energy release rate, J/m2 per Pa^2
    p_stress_pa: list[float]          # pressure meeting the stress condition at each da
    p_energy_pa: list[float]          # pressure meeting the energy condition at each da
    burst_pa: float                   # predicted burst (upper end of the one-row bracket)
    burst_low_pa: float               # lower end of the one-row bracket
    debond_at_burst_mm: float
    bracketed: bool                   # False if the crossing fell outside the da tried
    seconds: float
    n_solves: int = 0
    notes: list[str] = field(default_factory=list)

    @property
    def stress_only_pa(self) -> float:
        """The stress condition alone at the shortest debond (mesh-dependent)."""
        return self.p_stress_pa[0]

    @property
    def energy_only_pa(self) -> float:
        """The energy condition alone at the shortest debond (mesh-dependent)."""
        return self.p_energy_pa[0]

    def to_dict(self) -> dict:
        return {
            "interface": self.interface, "side": self.side,
            "reference_pa": self.reference_pa, "strength_kpa": self.strength_kpa,
            "fracture_energy_j_m2": self.fracture_energy_j_m2,
            "burst_kpa": self.burst_pa / 1e3, "burst_low_kpa": self.burst_low_pa / 1e3,
            "debond_at_burst_um": self.debond_at_burst_mm * 1e3,
            "bracketed": self.bracketed, "n_solves": self.n_solves,
            "seconds": round(self.seconds, 1),
            "samples": [{"debond_um": a * 1e3, "p_stress_kpa": _finite(ps / 1e3),
                         "p_energy_kpa": _finite(pe / 1e3)}
                        for a, ps, pe in zip(self.debond_mm, self.p_stress_pa,
                                             self.p_energy_pa)],
            "notes": list(self.notes),
        }


def _finite(x: float) -> float | None:
    return float(x) if np.isfinite(x) else None


def coupled_criterion(domain: VoxelDomain, loads: Loads, interface: str, target: int,
                      strength_kpa: float, fracture_energy_j_m2: float, *,
                      side: str | None = None, reference: Solution | None = None,
                      max_debond_mm: float = DEFAULT_MAX_DEBOND_MM,
                      max_solves: int = 12, element: str = "hex1",
                      cache: dict | None = None) -> CoupledResult:
    """Lowest pressure at which some debond length meets both conditions.

    The stress condition is read for EVERY row of bond from the one intact solve (it
    needs only the intact peel stress), so it costs nothing. The energy condition needs a
    solve per debond length, so the crossing is found by bisection on the row count:
    f(k) = p_stress(k) - p_energy(k) is negative for short debonds and positive for long
    ones, and the answer is bracketed to one row of the grid. `burst_low_pa` and
    `burst_pa` are the two ends of that bracket.

    `loads` must put a nonzero reference pressure on the target's cavity; every result is
    reported per unit of that pressure and the burst is scaled from it.

    `cache` (any dict, shared between calls on the same domain, loads, interface and side)
    keeps the debond solves, so a second strength / fracture-energy pair costs nothing.
    """
    sol1 = reference or solve(domain, loads, element=element)
    p_ref = float(np.asarray(loads.group_pa)[target])
    if p_ref <= 0:
        raise SolidError("the coupled criterion needs a positive reference pressure on the target")
    side = side or worst_side(sol1, interface, target)
    rows = edge_rows(domain, interface, target, side, max_mm=max_debond_mm)
    prof = peel_profile(sol1, interface, rows)
    n_rows = rows.row_far_mm.size
    area = np.outer(np.diff(domain.x), np.diff(domain.y))
    sigma_c = strength_kpa * 1e-3                    # MPa
    gc = fracture_energy_j_m2

    run_min = np.minimum.accumulate(np.where(np.isfinite(prof), prof, -np.inf))
    per_pa_s = run_min / p_ref                       # MPa per Pa, for k = 1..n_rows
    with np.errstate(divide="ignore"):
        p_s_all = np.where(per_pa_s > 0, sigma_c / np.where(per_pa_s > 0, per_pa_s, 1.0),
                           np.inf)

    shared = cache if cache is not None else {}
    used: set[int] = set()
    seconds = [sol1.seconds if reference is None else 0.0]

    def energy(k: int) -> tuple[float, float]:
        """(G per Pa^2, p_energy) with the first k rows debonded."""
        key = (interface, side, k)
        if key not in shared:
            region = (rows.row_of >= 0) & (rows.row_of < k)
            cracked = replace(domain, cracks={interface: region},
                              crack_groups={interface: target})
            sol2 = solve(cracked, loads, element=element)
            seconds.append(sol2.seconds)
            d_area = float(area[region].sum())
            g = (sol2.work_nmm - sol1.work_nmm) / (2.0 * d_area) * J_PER_M2_PER_N_PER_MM
            shared[key] = g / p_ref ** 2
        used.add(k)
        g_per = shared[key]
        return g_per, (float(np.sqrt(gc / g_per)) if g_per > 0 else float("inf"))

    def f(k: int) -> bool:
        """True when the stress condition is the harder one at k rows (past the crossing)."""
        return p_s_all[k - 1] >= energy(k)[1]

    notes: list[str] = []
    # the stress condition can only be met where the intact peel stress is tensile
    k_max = int(np.sum(np.isfinite(p_s_all))) or 1
    lo, hi = 1, n_rows
    if f(1):
        bracketed = False
        lo_k, hi_k = 1, 1
        notes.append(f"the stress condition governed even at the shortest debond "
                     f"({rows.row_far_mm[0] * 1e3:.3g} um): the crossing is below the grid's "
                     f"edge cell, so refine the mesh at the cavity edge")
    elif not f(n_rows) and np.isfinite(p_s_all[n_rows - 1]):
        bracketed = False
        lo_k, hi_k = n_rows, n_rows
        notes.append(f"the energy condition still governed at the longest debond tried "
                     f"({rows.row_far_mm[-1] * 1e3:.3g} um): the burst is at most the value "
                     f"reported; allow a longer debond (max_debond_mm) to find it")
    else:
        bracketed = True
        # f(lo) False, f(hi) True; tighten to adjacent rows
        hi = min(hi, k_max + 1) if k_max < n_rows else hi
        if hi > n_rows:
            hi = n_rows
        while hi - lo > 1 and len(used) < max_solves:
            mid = int(round(np.sqrt(lo * hi))) if hi > 2 * lo else (lo + hi) // 2
            mid = min(max(mid, lo + 1), hi - 1)
            if f(mid):
                hi = mid
            else:
                lo = mid
        if hi - lo > 1:
            notes.append(f"bisection stopped at {len(used)} solves with rows {lo}..{hi} "
                         f"still apart")
        lo_k, hi_k = lo, hi

    if bracketed:
        pe_lo, pe_hi = energy(lo_k)[1], energy(hi_k)[1]
        ps_lo, ps_hi = float(p_s_all[lo_k - 1]), float(p_s_all[hi_k - 1])
        burst = min(pe_lo, ps_hi)                    # first k where both are met
        burst_low = max(ps_lo, pe_hi)                # the true crossing is above this
        burst_low = min(burst_low, burst)
        da_star = float(rows.row_far_mm[hi_k - 1] if ps_hi <= pe_lo else rows.row_far_mm[lo_k - 1])
    else:
        k = lo_k
        burst = max(float(p_s_all[k - 1]), energy(k)[1])
        # Unbracketed either way, the stress condition at k is still a LOWER bound: it can
        # only get harder as the debond lengthens (the minimum over a longer stretch of
        # bond), so no debond, however long, forms below it.
        burst_low = min(float(p_s_all[k - 1]), burst)
        da_star = float(rows.row_far_mm[k - 1])

    ks = sorted(used)
    return CoupledResult(
        interface, side, p_ref, strength_kpa, gc,
        [float(rows.row_far_mm[k - 1]) for k in ks], [float(per_pa_s[k - 1]) for k in ks],
        [energy(k)[0] for k in ks], [float(p_s_all[k - 1]) for k in ks],
        [energy(k)[1] for k in ks], float(burst), float(burst_low), da_star, bracketed,
        float(sum(seconds)), len(seconds) - 1, notes)
