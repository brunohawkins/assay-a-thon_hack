"""One chip through the structural checks: does the body hold what it is asked to hold?

For each TARGET (the chip's widest distinct chambers, where the lid is least supported)
a window of the chip around it is solved, and six questions are answered:

  bond          Lid-bond burst pressure by the coupled stress-and-energy criterion
                (bond.py), twice: with the contract's literature bond and with the weak
                bond that the only published thermal-fusion burst series implies. The
                verdict uses the weak bond. Judged against the protocol's own peak pressure
                (from the CFD) and the contract's demo drive ceiling.
  bonding_sag   The lid pressed into the chamber by the bonding press, at the bonding
                temperature, between two bounds: a compliant pad (uniform pressure, the
                worst case) and a rigid platen (uniform displacement, the best case).
                Elastic only: near Tg the polymer creeps, so this is a LOWER bound on sag.
  rigid_wall    The CFD assumes rigid walls. How much the chamber depth changes at the
                protocol's own peak pressure, against the 1% that keeps the CFD's
                resistance (depth^-3) within 3%.
  stress        The worst element-average von Mises stress in the body at the demo drive
                pressure, against the material's design stress, and against its crazing
                stress when the protocol uses an organic solvent or alcohol.
  weir_gap      For a weir in the window, how far the lid lifts off the crest under
                pressure, against the CFD's retention limit (the gap at which the smallest
                capsule slips through). This is the check that is about the CELLS.
  pillars       For a `pillar_array` chamber, the same lid with the pillars
                `parts/sizers.py` would place, so the contract's lid-support rule is tested
                rather than assumed.

Every number that crosses a line becomes a `cfd.model.Finding` with the contract it came
from, so the FEA's findings read exactly like the CFD's.
"""

from __future__ import annotations

import json
import math
import time
from dataclasses import replace
from pathlib import Path
from typing import Any, Callable

import numpy as np

from assay2chip.cfd.model import Finding
from assay2chip.foam import mesh as foam_mesh
from assay2chip.lib import contracts

from . import bond as B
from . import materials as M
from .geometry import (GeometryError, GridSettings, PillarGrid, PlanGeometry, build_domain,
                       stack_of)
from .loads import OperatingLoads, demo_drive_pa, describe, operating_loads
from .solid import Elastic, Loads, SolidError, solve

REFERENCE_PA = 1000.0                      # every per-unit result is per kPa
SAG_LADDER = ((1.0, "blocker"), (0.25, "high"), (0.10, "medium"), (0.05, "low"))
WALL_LADDER = ((0.10, "high"), (0.03, "medium"), (0.01, "low"))
STRESS_LADDER = ((2.0, "blocker"), (1.25, "high"), (1.0, "medium"), (0.9, "low"))
WEIR_LADDER = ((1.0, "high"), (0.5, "medium"), (0.25, "low"))
NEAR_TG_C = 20.0
#: Window margin round a target, mm, at least: room for the longest debond and the lid's
#: own bending length on every side (see `_reach`).
MARGIN_MM = 2.0
#: Plan cells a window may use before its coarse cell size grows to fit.
PLAN_CELL_BUDGET = 3000


def chip_grid(h_fine_mm: float = 0.05) -> GridSettings:
    """The default chip grid. validate.py shows the bond answer moves under 5% from this
    grid to one twice as fine on module4_v1 (the convergence check)."""
    return GridSettings(h_coarse_mm=0.25, h_fine_mm=h_fine_mm, band_mm=0.15,
                        hz_fine_mm=0.05, growth=1.3)


def _ladder(ratio: float | None, ladder) -> str | None:
    if ratio is None or not math.isfinite(ratio):
        return None
    for threshold, name in ladder:
        if ratio >= threshold:
            return name
    return None


def pick_targets(geom: PlanGeometry, n: int = 2) -> list[str]:
    """The `n` widest DISTINCT chambers: four identical chambers are one target.

    Chambers only. Channels and lanes on these chips are 0.2-0.3 mm wide; a lid's bending
    and its bond's peel load grow as the span squared or faster, so the widest chamber is
    the critical lid, and every channel that enters a target's window is in its solve.
    """
    seen, out = set(), []
    for f in sorted((f for f in geom.features if f.kind == "chamber"),
                    key=lambda f: (-f.span_mm, -f.span_max_mm, f.id)):
        key = (round(f.span_mm, 2), round(f.span_max_mm, 2), f.block)
        if key in seen:
            continue
        seen.add(key)
        out.append(f.id)
        if len(out) >= n:
            break
    return out


def _reach(lid_mm: float) -> tuple[float, float]:
    """(longest debond tried, window margin), mm.

    A clamped lid's edge peel stress turns compressive about three lid thicknesses out
    (validate.py, the strip check), and the coupled criterion's crossing is always inside
    that, so debonds out to 3 lid thicknesses + 0.5 mm bracket it; the window leaves one
    more lid thickness of intact bond beyond the longest debond.
    """
    debond = 3.0 * lid_mm + 0.5
    return debond, max(MARGIN_MM, debond + max(lid_mm, 0.5))


def _length(mm: float) -> str:
    return f"{mm:.3g} mm" if abs(mm) >= 1.0 else f"{mm * 1e3:.3g} um"


def _range(lo_pa: float, hi_pa: float) -> str:
    if abs(hi_pa - lo_pa) <= 0.005 * max(abs(hi_pa), 1e-9):
        return describe(hi_pa)
    return f"{describe(lo_pa)} to {describe(hi_pa)}"


def _check(name: str, status: str, **kw: Any) -> dict:
    out = {"check": name, "status": status}
    out.update(kw)
    return out


class ChipAnalysis:
    """Everything the FEA found on one chip: `checks` (pass and fail) and `findings`."""

    def __init__(self, chip_path: Path | str, *, protocol_path: Path | str | None = None,
                 targets: list[str] | None = None, n_targets: int = 2,
                 grid: GridSettings | None = None, coupled: bool = True,
                 pillar_test: bool = True, log: Callable[[str], None] | None = None):
        self.chip_path = Path(chip_path)
        self.chip = json.loads(self.chip_path.read_text())
        self.chip_id = str(self.chip.get("id") or self.chip_path.stem)
        self.protocol_path = protocol_path
        self.requested_targets = targets
        self.n_targets = n_targets
        self.grid = grid or chip_grid()
        self.coupled = coupled
        self.pillar_test = pillar_test
        self.log = log or (lambda msg: None)
        self.findings: list[Finding] = []
        self.checks: list[dict] = []
        self.targets: list[dict] = []
        self.assumptions: list[str] = []
        self.materials: dict[str, Any] = {}
        self.loads: OperatingLoads | None = None
        self.unresolved: list[dict] = []
        self.unrepresented: list[dict] = []
        self.solutions: dict[str, Any] = {}       # for figures
        self.seconds = 0.0

    # -- findings ------------------------------------------------------------------------

    def finding(self, cls: str, severity: str, *, metric: str, message: str,
                feature_id: str = "", value: float | None = None, limit: float | None = None,
                units: str = "", fix_hint: str = "", source: str = "", assumption: bool = False,
                audit: dict | None = None, step: str | None = None) -> None:
        fid = f"fea:{self.chip_id}:{cls}:{feature_id or 'chip'}:{metric}"
        self.findings.append(Finding(
            id=fid, cls=cls, severity=severity, chip_id=self.chip_id, feature_id=feature_id,
            step=step, metric=metric, value=None if value is None else float(value),
            limit=None if limit is None else float(limit), units=units, message=message,
            fix_hint=fix_hint, source=source, assumption=assumption, audit=audit or {}))

    # -- the run -------------------------------------------------------------------------

    def run(self) -> "ChipAnalysis":
        t0 = time.monotonic()
        try:
            self._run()
        finally:
            self.seconds = time.monotonic() - t0
        return self

    def _run(self) -> None:
        try:
            geom = PlanGeometry(self.chip)
            stack = stack_of(self.chip, geom.depth_mm)
        except (GeometryError, SolidError) as exc:
            self.finding("structure", "high", metric="geometry_buildable",
                         message=f"the FEA could not build this chip's solid: {exc}",
                         source="assay2chip/fea/geometry.py")
            return
        self.geom, self.stack = geom, stack
        self.unresolved, self.unrepresented = geom.unresolved, geom.unrepresented
        if stack.note:
            self.assumptions.append(stack.note)

        # materials --------------------------------------------------------------------
        mech: dict[str, M.Mechanical] = {}
        for layer in stack.layers:
            try:
                mech[layer.role] = M.mechanical(layer.material)
            except M.MaterialError as exc:
                self.finding(
                    "material", "high", metric="material_in_contract", feature_id=layer.id,
                    message=(f"layer {layer.id} is {layer.material!r}, which "
                             f"contracts/materials.json cannot resolve to elastic properties "
                             f"({exc}); nothing structural can be checked on this chip"),
                    fix_hint="use a material id or alias from contracts/materials.json, or "
                             "add the alias there",
                    source="contracts/materials.json")
                self.checks.append(_check("material", "unchecked", layer=layer.id,
                                          material=layer.material, why=str(exc)))
                return
        self.mech = mech
        lid = stack.lid
        self.bonding = M.bonding(lid.material)
        try:
            self.tg_c = M.glass_transition_c(lid.material)
        except M.MaterialError:
            self.tg_c = None
        self.materials = {
            role: {"material": m.material, "E_mpa_23c": m.youngs_modulus.value,
                   "E_status": m.youngs_modulus.status, "nu": m.poisson_ratio.value,
                   "nu_status": m.poisson_ratio.status,
                   "design_stress_mpa": m.design_stress.value if m.design_stress else None}
            for role, m in mech.items()}
        self.materials["bond"] = {
            "material": self.bonding.material,
            "pull_off_kpa": _q(self.bonding.pull_off_strength),
            "fracture_energy_j_m2": _q(self.bonding.fracture_energy),
            "bonding_temp_c": _q(self.bonding.bonding_temp),
            "bonding_pressure_mpa": _q(self.bonding.bonding_pressure),
            "weak_bond_fracture_energy_j_m2": B.WEAK_BOND_GC_J_M2,
            "note": self.bonding.note}

        # loads --------------------------------------------------------------------------
        self.log(f"  CFD loads for {self.chip_id} ...")
        self.loads = operating_loads(self.chip_path, self.protocol_path)
        for gap in self.loads.gaps:
            self.assumptions.append(gap)
        drive = demo_drive_pa()
        self.drive = drive
        t_op = self.loads.max_temp_c
        try:
            self.op_props = {r: m.elastic(t_op) for r, m in mech.items()}
        except M.MaterialError as exc:
            self.finding(
                "material", "medium", metric="modulus_at_operating_temperature",
                message=(f"the protocol reaches {t_op:g} C (step {self.loads.hot_step}) and "
                         f"{exc}; the operating checks use the hottest characterised "
                         f"modulus instead, which overstates the stiffness"),
                source="contracts/materials.json modulus_vs_temperature_mpa", assumption=True)
            self.op_props = {r: m.elastic(m.modulus_points[-1][0] if m.modulus_points else None)
                             for r, m in mech.items()}
        if self.tg_c is not None and t_op >= self.tg_c - NEAR_TG_C:
            self.finding(
                "stress", "high" if t_op >= self.tg_c - 5 else "medium",
                metric="operating_temperature_vs_tg", value=t_op, limit=self.tg_c - NEAR_TG_C,
                units="C",
                message=(f"the protocol holds the chip at {t_op:g} C, within {self.tg_c - t_op:g} "
                         f"C of the lid's Tg ({self.tg_c:g} C): the polymer creeps there, and "
                         f"an elastic model understates how far a loaded lid moves over a long "
                         f"hold"),
                fix_hint="a higher-Tg grade for a hot chip (contracts/materials.json pcr_98c_status)",
                source="contracts/materials.json glass_transition_c")

        targets = self.requested_targets or pick_targets(geom, self.n_targets)
        if not targets:
            self.checks.append(_check("targets", "unchecked", why="no chamber to load"))
            return
        for fid in targets:
            self.log(f"  target {fid} ...")
            try:
                self.targets.append(self._target(fid))
            except (SolidError, GeometryError) as exc:
                self.finding("structure", "medium", metric="target_solved", feature_id=fid,
                             message=f"the FEA could not solve the window round {fid}: {exc}",
                             source="assay2chip/fea")

    # -- one target -----------------------------------------------------------------------

    def _grid_for(self, window) -> GridSettings:
        """The chip grid, with the coarse cell grown to fit a big window and the fine cell
        shrunk under a thin lid: the bond's crossing sits within about one lid thickness
        of the edge, and needs several cells across it."""
        g = self.grid
        w, h = window.size
        h_coarse = max(g.h_coarse_mm, math.sqrt(w * h / PLAN_CELL_BUDGET))
        h_fine = min(g.h_fine_mm, self.stack.lid.thickness_mm / 6.0)
        return replace(g, h_coarse_mm=h_coarse, h_fine_mm=h_fine)

    def _target(self, fid: str) -> dict:
        geom, stack = self.geom, self.stack
        feat = geom.feature(fid)
        self.max_debond_mm, margin = _reach(stack.lid.thickness_mm)
        window = geom.window(fid, margin)
        grid = self._grid_for(window)
        dom = build_domain(geom, stack, window, self.op_props, grid)
        tk = geom.index[fid]
        fp = dom.meta["fluid_plan"]
        in_target = fp == tk
        depth = stack.depth_mm
        out: dict[str, Any] = {
            "feature_id": fid, "block": feat.block, "span_mm": feat.span_mm,
            "span_long_mm": feat.span_max_mm, "lid_mm": stack.lid.thickness_mm,
            "base_mm": stack.base.thickness_mm, "depth_mm": depth,
            "window_mm": dom.meta["window"], "cut_sides": dom.meta["cut"],
            "grid": {"cells": list(dom.shape), "solid_cells": dom.n_solid_cells,
                     "h_fine_mm": dom.meta["h_fine_mm"], "h_coarse_mm": dom.meta["h_coarse_mm"],
                     "under_resolved_channels": dom.meta["under_resolved"]},
            "operating_temp_c": self.loads.max_temp_c,
            "E_operating_mpa": {r: e.e_mpa for r, e in self.op_props.items()},
            "checks": []}
        present = sorted({geom.features[k].id for k in np.unique(fp[fp >= 0])})
        p_op, p_step = self.loads.peak_for(present)
        self.op_known = self.loads.n_scenarios > 0
        out["operating_peak_kpa"] = p_op / 1e3 if self.op_known else None
        out["operating_peak_step"] = p_step
        drive_pa = self.drive.pa if self.drive else None

        # proof solve, 1 kPa on every cavity --------------------------------------------
        loads = Loads(group_pa=np.full(len(dom.groups), REFERENCE_PA), note="1 kPa proof")
        sol = solve(dom, loads)
        self.log(f"    proof: {sol.solver}, {sol.seconds:.0f}s, equilibrium {sol.equilibrium_error:.1e}")
        gap = sol.gap_change_mm(dom.meta["k_floor"], dom.meta["k_ceiling"])
        open_per_kpa = float(np.nanmax(np.where(in_target, gap, np.nan)))
        vm_per_kpa = float(sol.von_mises.max())
        out["proof"] = {"solver": sol.solver, "seconds": round(sol.seconds, 1),
                        "equilibrium_error": sol.equilibrium_error, "residual": sol.residual,
                        "n_dofs": sol.n_dofs, "depth_change_nm_per_kpa": open_per_kpa * 1e6,
                        "von_mises_max_kpa_per_kpa": vm_per_kpa * 1e3,
                        "max_principal_kpa_per_kpa": float(sol.max_principal.max()) * 1e3}
        self.solutions[fid] = {"domain": dom, "proof": sol}

        self._rigid_wall(out, fid, open_per_kpa, p_op, p_step, drive_pa, depth)
        self._stress(out, fid, vm_per_kpa, p_op, drive_pa)
        self._weirs(out, fid, dom, gap, p_op, drive_pa)
        if self.coupled:
            self._bond(out, fid, dom, loads, sol, tk, p_op, p_step, drive_pa)
        self._bonding_sag(out, fid, dom, in_target, depth, pillars=None)
        if self.pillar_test and feat.block == "pillar_array":
            self._pillar_test(out, fid, window, grid, depth)
        self.checks.extend(out["checks"])
        return out

    # -- the checks ------------------------------------------------------------------------

    def _rigid_wall(self, out, fid, open_per_kpa, p_op, p_step, drive_pa, depth):
        frac_op = open_per_kpa * (p_op / 1e3) / depth
        frac_drive = open_per_kpa * (drive_pa / 1e3) / depth if drive_pa else None
        if not self.op_known:
            out["checks"].append(_check(
                "rigid_wall", "unchecked", feature_id=fid, at_drive=frac_drive,
                why=(f"no CFD operating pressure to judge the CFD's rigid-wall assumption at; "
                     f"at the {describe(drive_pa or 0)} demo drive ceiling the depth changes "
                     f"by {(frac_drive or 0) * 100:.2g}%")))
            return
        sev = _ladder(frac_op, WALL_LADDER)
        msg = (f"{fid}: at the protocol's peak pressure on it ({describe(p_op)}) the chamber "
               f"depth changes by {frac_op * 100:.2g}% ({open_per_kpa * p_op / 1e3 * 1e6:.3g} nm "
               f"of {depth * 1e3:.0f} um)")
        if frac_drive is not None:
            msg += f"; at the {describe(drive_pa)} demo drive ceiling, {frac_drive * 100:.2g}%"
        out["checks"].append(_check(
            "rigid_wall", "fail" if sev else "pass", feature_id=fid, value=frac_op, limit=0.01,
            units="fraction of depth", at_drive=frac_drive, message=msg + "."))
        if sev:
            self.finding("rigid_wall", sev, metric="depth_change_at_operating_peak",
                         feature_id=fid, value=frac_op, limit=0.01, units="fraction",
                         step=p_step,
                         message=msg + ". The CFD's resistance goes as depth^-3, so its "
                                       "pressures are off by about three times this.",
                         fix_hint="a thicker lid, or lid-support pillars across the span",
                         source="assay2chip/fea rigid-wall check (1% depth -> 3% resistance)")

    def _stress(self, out, fid, vm_per_kpa, p_op, drive_pa):
        p_judge = max(p_op, drive_pa or 0.0)
        vm = vm_per_kpa * p_judge / 1e3
        allow = [(m.allowable_stress.value, r, m) for r, m in self.mech.items()
                 if m.allowable_stress is not None]
        if not allow:
            out["checks"].append(_check("stress", "unchecked", feature_id=fid,
                                        why="no design or tensile stress in the contract"))
            return
        limit, role, m = min(allow, key=lambda a: a[0])
        ratio = vm / limit
        sev = _ladder(ratio, STRESS_LADDER)
        msg = (f"{fid}: worst element-average von Mises stress {vm * 1e3:.3g} kPa at "
               f"{describe(p_judge)}, against the {m.material} design stress {limit:g} MPa "
               f"({ratio:.2g} of it). The peak sits at a re-entrant corner where the elastic "
               f"stress is singular, so it grows with mesh refinement; the margin is what matters")
        out["checks"].append(_check("stress", "fail" if sev else "pass", feature_id=fid,
                                    value=vm, limit=limit, units="MPa", message=msg + "."))
        if sev:
            self.finding("stress", sev, metric="von_mises_vs_design_stress", feature_id=fid,
                         value=vm, limit=limit, units="MPa", message=msg + ".",
                         source=f"contracts/materials.json {m.material}.mechanical",
                         assumption=m.allowable_stress.status != "VERIFIED")
        if self.loads.solvents:
            craze = [(mm.craze_stress_alcohol.value, mm) for mm in self.mech.values()
                     if mm.craze_stress_alcohol is not None]
            if craze:
                c, mm = min(craze, key=lambda a: a[0])
                r = vm / c
                sev = _ladder(r, STRESS_LADDER)
                out["checks"].append(_check(
                    "crazing", "fail" if sev else "pass", feature_id=fid, value=vm, limit=c,
                    units="MPa", solvents=self.loads.solvents,
                    message=(f"{fid}: {vm * 1e3:.3g} kPa against the {mm.material} craze "
                             f"stress in alcohol, {c:g} MPa; the protocol uses "
                             f"{', '.join(self.loads.solvents)}.")))
                if sev:
                    self.finding("stress", sev, metric="stress_vs_craze_stress", feature_id=fid,
                                 value=vm, limit=c, units="MPa",
                                 message=f"{fid} is stressed past the crazing stress in alcohol",
                                 source=f"contracts/materials.json {mm.material}.mechanical")
            else:
                out["checks"].append(_check(
                    "crazing", "unchecked", feature_id=fid, solvents=self.loads.solvents,
                    why="no crazing stress in the contract for this material"))
                self.finding(
                    "stress", "low", metric="crazing_unchecked", feature_id=fid,
                    message=(f"the protocol runs {', '.join(self.loads.solvents)} through a "
                             f"{self.mech['lid'].material} chip and the contract has no crazing "
                             f"stress for it, so solvent cracking is unchecked"),
                    fix_hint="add a craze-stress value for the grade, or a coupon soak test",
                    source="contracts/materials.json")

    def _weirs(self, out, fid, dom, gap, p_op, drive_pa):
        crests = [c for c in self.geom.plan.crests]
        if not crests:
            return
        xc, yc, _ = dom.centres
        pad = float(max(np.diff(dom.x).max(), np.diff(dom.y).max()))
        limit_um, why = _retention_headroom()
        for crest in crests:
            m = foam_mesh._rasterise(crest["stamps"], xc, yc, pad)
            if not m.any():
                continue
            lift_per_kpa = float(np.nanmax(np.where(m, gap, np.nan)))
            if not math.isfinite(lift_per_kpa):
                continue
            p_ch = self.loads.peak_pa.get(crest["chamber"], p_op)
            at_op = lift_per_kpa * p_ch / 1e3 * 1e3            # um
            at_drive = lift_per_kpa * (drive_pa or 0) / 1e3 * 1e3
            headroom = (limit_um - crest["gap_um"]) if limit_um is not None else None
            ratio = (at_drive / headroom) if headroom and headroom > 0 else None
            sev = _ladder(ratio, WEIR_LADDER)
            msg = (f"weir crest of {crest['chamber']} ({crest['wall']}, nominal gap "
                   f"{crest['gap_um']:g} um): the lid lifts " +
                   (f"{at_op * 1e3:.3g} nm at the protocol's {describe(p_ch)} and "
                    if self.op_known else "") +
                   f"{at_drive:.3g} um at the {describe(drive_pa or 0)} demo drive")
            if headroom is not None:
                msg += (f", against {headroom:.3g} um of headroom before the gap reaches the "
                        f"retention limit ({why})")
            out["checks"].append(_check(
                "weir_gap", "fail" if sev else "pass", feature_id=crest["chamber"],
                value=at_drive, limit=headroom, units="um", at_operating_um=at_op,
                message=msg + "."))
            if sev:
                self.finding("weir_gap", sev, metric="lid_lift_at_crest_vs_retention_headroom",
                             feature_id=crest["chamber"], value=at_drive, limit=headroom,
                             units="um", message=msg + ".",
                             fix_hint="a thicker or stiffer lid over the weir, or a lower drive",
                             source="contracts/parameters.json trap.gap_factor_high; "
                                    "assay2chip/cfd/particles.py")

    def _bond(self, out, fid, dom, loads, sol, tk, p_op, p_step, drive_pa):
        b = self.bonding
        if b.pull_off_strength is None or b.fracture_energy is None:
            out["checks"].append(_check("bond", "unchecked", feature_id=fid, why=b.note))
            self.finding(
                "bond", "medium", metric="bond_data_in_contract", feature_id=fid,
                message=(f"no bond strength and fracture energy for {b.material} in "
                         f"contracts/materials.json ({b.note}); the lid bond's burst "
                         f"pressure on {fid} is unchecked"),
                fix_hint="burst-test a bonded coupon of this grade from our own press",
                source="contracts/materials.json bonding")
            return
        cache: dict = {}
        side = B.worst_side(sol, "lid", tk)
        lit = B.coupled_criterion(dom, loads, "lid", tk, b.pull_off_strength.value,
                                  b.fracture_energy.value, side=side, reference=sol, cache=cache,
                                  max_debond_mm=self.max_debond_mm)
        weak = B.coupled_criterion(dom, loads, "lid", tk, b.pull_off_strength.value,
                                   B.WEAK_BOND_GC_J_M2, side=side, reference=sol, cache=cache,
                                   max_debond_mm=self.max_debond_mm)
        self.log(f"    bond: literature {lit.burst_low_pa / 1e3:.0f}-{lit.burst_pa / 1e3:.0f} kPa, "
                 f"weak {weak.burst_low_pa / 1e3:.0f}-{weak.burst_pa / 1e3:.0f} kPa "
                 f"({len(cache)} debond solves)")
        out["bond"] = {"side": side, "literature": lit.to_dict(), "weak_bond": weak.to_dict(),
                       "debond_solves": len(cache)}
        self.solutions[fid]["bond"] = (lit, weak)
        burst = weak.burst_low_pa
        assumption = not (b.pull_off_strength.verified and b.fracture_energy.verified)
        if lit.burst_low_pa < max(p_op, 1e-9):
            sev = "blocker"
        elif burst < p_op:
            sev = "blocker"
        elif drive_pa and burst < drive_pa:
            sev = "high"
        elif drive_pa and burst < 2 * drive_pa:
            sev = "low"
        else:
            sev = None
        margin_drive = burst / drive_pa if drive_pa else None
        msg = (f"{fid}: the lid bond bursts at about {_range(burst, weak.burst_pa)} with a weak bond "
               f"(fracture energy {B.WEAK_BOND_GC_J_M2:g} J/m2) and "
               f"{_range(lit.burst_low_pa, lit.burst_pa)} with the literature bond "
               f"({b.pull_off_strength.value:g} kPa pull-off, {b.fracture_energy.status}; "
               f"{b.fracture_energy.value:g} J/m2, {b.fracture_energy.status}). " +
               (f"The protocol peaks at {describe(p_op)} here" if self.op_known else
                "The protocol's own pressure is unknown (the CFD did not run)"))
        if drive_pa:
            msg += f"; the demo drive ceiling is {describe(drive_pa)} ({margin_drive:.3g}x margin)"
        notes = lit.notes + weak.notes
        if notes:
            msg += ". " + " ".join(sorted(set(notes)))
        out["checks"].append(_check("bond", "fail" if sev else "pass", feature_id=fid,
                                    value=burst / 1e3, limit=(drive_pa or p_op) / 1e3,
                                    units="kPa", margin_over_drive=margin_drive,
                                    message=msg + "."))
        if sev:
            self.finding("bond", sev, metric="weak_bond_burst_vs_pressure", feature_id=fid,
                         value=burst / 1e3, limit=(drive_pa or p_op) / 1e3, units="kPa",
                         step=p_step, message=msg + ".",
                         fix_hint="a thicker lid, a narrower span or pillars, or a stronger "
                                  "bond (higher press pressure, solvent assistance)",
                         source="contracts/materials.json bonding; assay2chip/fea/bond.py",
                         assumption=assumption,
                         audit={"literature": lit.to_dict(), "weak_bond": weak.to_dict()})

    def _bonding_props(self) -> tuple[dict[str, Elastic] | None, float | None, float | None, str]:
        b = self.bonding
        if b.bonding_temp is None or b.bonding_pressure is None:
            return None, None, None, (f"no bonding temperature or press pressure for "
                                      f"{b.material} in contracts/materials.json")
        t = b.bonding_temp.value
        try:
            props = {r: m.elastic(t) for r, m in self.mech.items()}
        except M.MaterialError as exc:
            return None, t, b.bonding_pressure.value, str(exc)
        return props, t, b.bonding_pressure.value, ""

    def _bonding_sag(self, out, fid, dom, in_target, depth, pillars=None, label="bonding_sag"):
        props, t_bond, p_mpa, why = self._bonding_props()
        if props is None:
            out["checks"].append(_check(label, "unchecked", feature_id=fid, why=why))
            if label == "bonding_sag":
                self.finding("bonding_sag", "medium", metric="bonding_recipe_in_contract",
                             feature_id=fid, message=f"bonding sag on {fid} is unchecked: {why}",
                             fix_hint="add the bonding recipe and E(T) for this grade",
                             source="contracts/materials.json")
            return None
        hot = replace(dom, props=[props["base"], props["fluidic"], props["lid"]])
        n = len(dom.groups)
        pad_sol = solve(hot, Loads(group_pa=np.zeros(n), top_pa=p_mpa * 1e6, note="pad"))
        gap = pad_sol.gap_change_mm(dom.meta["k_floor"], dom.meta["k_ceiling"])
        sag_pad = -float(np.nanmin(np.where(in_target, gap, np.nan)))
        rig = solve(hot, Loads(group_pa=np.zeros(n), top_uz_mm=1e-3, note="rigid platen"))
        mean_p = rig.platen_force_n / rig.platen_area_mm2          # MPa per um of press
        gap_r = rig.gap_change_mm(dom.meta["k_floor"], dom.meta["k_ceiling"])
        scale = p_mpa / mean_p if mean_p > 0 else float("nan")
        sag_rigid = -float(np.nanmin(np.where(in_target, gap_r, np.nan))) * scale
        ratio = sag_pad / depth
        sev = _ladder(ratio, SAG_LADDER)
        near_tg = self.tg_c is not None and t_bond >= self.tg_c - NEAR_TG_C
        head = (f"{fid}: pressed at {p_mpa:g} MPa and {t_bond:g} C "
                f"(E = {props['lid'].e_mpa:.0f} MPa), the {self.stack.lid.thickness_mm:g} mm lid ")
        if ratio >= 1.0:
            msg = (head + f"would sag {_length(sag_pad)} elastically under a compliant pad, "
                   f"{ratio:.3g} times the {depth * 1e3:.0f} um depth: it reaches the floor, so "
                   f"the chamber closes and bonds shut (the linear model stops being valid at "
                   f"contact; the verdict does not depend on how far past it). Under a rigid "
                   f"platen it sags {_length(sag_rigid)}")
        else:
            msg = (head + f"sags {_length(sag_pad)} into the {depth * 1e3:.0f} um chamber under "
                   f"a compliant pad ({ratio * 100:.3g}% of the depth) and {_length(sag_rigid)} "
                   f"under a rigid platen")
        if near_tg:
            msg += (f". {t_bond:g} C is within {self.tg_c - t_bond:g} C of Tg "
                    f"({self.tg_c:g} C), where the polymer creeps, so elastic sag is a "
                    f"LOWER bound")
        rec = {"pressure_mpa": p_mpa, "temp_c": t_bond, "E_lid_mpa": props["lid"].e_mpa,
               "sag_pad_um": sag_pad * 1e3, "sag_rigid_um": sag_rigid * 1e3,
               "fraction_of_depth_pad": ratio, "near_tg": near_tg,
               "seconds": round(pad_sol.seconds + rig.seconds, 1)}
        if pillars:
            rec["pillars"] = pillars
        self.log(f"    {label}: pad {sag_pad * 1e3:.3g} um ({ratio * 100:.3g}% depth), "
                 f"rigid {sag_rigid * 1e3:.3g} um")
        out.setdefault("bonding", {})[label] = rec
        out["checks"].append(_check(label, "fail" if sev else "pass", feature_id=fid,
                                    value=ratio, limit=0.10, units="fraction of depth",
                                    message=msg + "."))
        if label == "bonding_sag":
            self.solutions[fid]["sag"] = pad_sol
        if sev and label == "bonding_sag":
            self.finding("bonding_sag", sev, metric="lid_sag_fraction_of_depth",
                         feature_id=fid, value=ratio, limit=0.10, units="fraction",
                         message=msg + ".",
                         fix_hint=("lid-support pillars (parts/sizers.py pillars_for_span), "
                                   "a thicker lid, or a lower press pressure"),
                         source=("contracts/materials.json bonding_temp_c, "
                                 "bonding_pressure_mpa, modulus_vs_temperature_mpa"),
                         assumption=True)
        return rec

    def _pillar_test(self, out, fid, window, grid, depth):
        """The same chamber with the pillars sizers.py would place, at both ends of the
        contract's pitch band."""
        from assay2chip.parts import derived

        tight, loose = derived.lid_support_pitch_mm()
        dia = max(contracts.floor("min_wall_mm"), contracts.floor("min_open_channel_mm"))
        for pitch in (tight, loose):
            grid_p = PillarGrid(pitch, dia, "parts/sizers.py pillars_for_span rule")
            dom = build_domain(self.geom, self.stack, window, self.op_props, grid,
                               pillars={fid: grid_p})
            count = dom.meta["pillars"][fid]["count"]
            if count == 0:
                out["checks"].append(_check(
                    f"bonding_sag_pillars_{pitch:g}mm", "skipped", feature_id=fid,
                    why=f"the chamber is narrower than the {pitch:g} mm pitch, so "
                        f"sizers.py places no pillar"))
                continue
            in_target = dom.meta["fluid_plan"] == self.geom.index[fid]
            label = f"bonding_sag_pillars_{pitch:g}mm"
            rec = self._bonding_sag(out, fid, dom, in_target, depth,
                                    pillars={"pitch_mm": pitch, "diameter_mm": dia,
                                             "count": count}, label=label)
            if rec is None:
                return
        base = out.get("bonding", {}).get("bonding_sag")
        tight_rec = out.get("bonding", {}).get(f"bonding_sag_pillars_{tight:g}mm")
        if base and tight_rec and tight_rec["fraction_of_depth_pad"] >= 0.10:
            self.finding(
                "bonding_sag", "high" if tight_rec["fraction_of_depth_pad"] >= 0.25 else "medium",
                metric="lid_sag_with_contract_pillars", feature_id=fid,
                value=tight_rec["fraction_of_depth_pad"], limit=0.10, units="fraction",
                message=(f"{fid}: even with the {tight_rec['pillars']['count']} pillars the "
                         f"contract's tightest {tight:g} mm pitch places, the lid sags "
                         f"{tight_rec['sag_pad_um']:.3g} um ({tight_rec['fraction_of_depth_pad'] * 100:.3g}% "
                         f"of the depth) under a compliant bonding pad"),
                fix_hint="a tighter pillar pitch than the contract's 5-10 mm band, or a thicker lid",
                source="contracts/blocks.json target_envelope.design_rules_at_this_scale",
                assumption=True)

    # -- output -----------------------------------------------------------------------------

    def to_dict(self) -> dict:
        return {
            "chip_id": self.chip_id, "chip": str(self.chip_path),
            "stack": [{"id": l.id, "role": l.role, "material": l.material,
                       "thickness_mm": l.thickness_mm} for l in getattr(self, "stack", None).layers]
            if getattr(self, "stack", None) else [],
            "materials": self.materials,
            "loads": self.loads.to_dict() if self.loads else None,
            "demo_drive_kpa": self.drive.pa / 1e3 if getattr(self, "drive", None) else None,
            "targets": self.targets, "checks": self.checks,
            "findings": [f.to_json() for f in self.findings],
            "assumptions": self.assumptions, "unresolved": self.unresolved,
            "unrepresented": self.unrepresented, "seconds": round(self.seconds, 1)}


def _q(q: M.Quantity | None) -> dict | None:
    if q is None:
        return None
    return {"value": q.value, "units": q.units, "status": q.status}


def _retention_headroom() -> tuple[float | None, str]:
    """The weir gap at which the smallest capsule slips through, um (cfd/particles.py)."""
    try:
        from assay2chip.cfd import particles
        classes = particles.particle_classes()
        hi = float(contracts.param("trap.gap_factor_high"))
        d_min = min(classes[k].d_min_um for k in ("capsule", "capsule_swollen") if k in classes)
        return hi * d_min, f"trap.gap_factor_high {hi:g} x the smallest capsule, {d_min:g} um"
    except Exception as exc:
        return None, f"retention limit unavailable ({type(exc).__name__})"


def analyse_chip(chip_path: Path | str, **kwargs: Any) -> ChipAnalysis:
    return ChipAnalysis(chip_path, **kwargs).run()
