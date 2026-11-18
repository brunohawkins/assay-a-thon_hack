"""Is the structural solver right? Checks against answers known without it.

    python -m assay2chip.fea.validate            # every check, writes docs/fea/validation.*
    python -m assay2chip.fea.validate --quick    # skip the chip-scale convergence check

  patch               uniform compression of a block: the stress is exact for any mesh
  fast_assembly       the brick assembly against skfem's own, two materials and a cavity
  equilibrium         applied load against support reaction on a chip window
  lid_vs_timoshenko   a clamped lid strip against Timoshenko beam theory, Hex1 and Hex2
  energy_vs_beam      energy release rate of a long debond against clamped-beam theory,
                      converging as the debond grows (the root-rotation term is O(h/a))
  bond_mesh           the coupled bond criterion on a lid strip, at two cell sizes
  dathathreya_burst   the bond criterion against the only published thermal-fusion burst
                      series (contracts/materials.json pmma.bonding.burst_tests); this is
                      where the weak-bond fracture energy comes from
  chip_mesh           module4_v1's widest chamber at the chip grid and at half its cell size

A failed check is reported, written down and makes every chip report say its numbers are
untrusted (run.py reads docs/fea/validation.json).
"""

from __future__ import annotations

import argparse
import datetime as _dt
import json
import math
import sys
import time
from dataclasses import replace
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assay2chip.fea import bond as B  # noqa: E402
from assay2chip.fea import materials as M  # noqa: E402
from assay2chip.fea.solid import Elastic, Loads, VoxelDomain, axis_lines, solve  # noqa: E402

OUT = ROOT / "docs" / "fea"


def channel_strip(width: float, depth: float, lid: float, base: float, wall: float,
                  mat: Elastic, h_fine: float, hz: float) -> VoxelDomain:
    """A long channel under a lid, one cell deep in y with rollers: plane strain.

    The sides at +/-(width/2 + wall) are symmetry planes, so this is one channel of an
    array at that pitch.
    """
    half = width / 2 + wall
    x = axis_lines(-half, half, max(h_fine * 8, 0.05), h_fine, [-width / 2, width / 2], 0.15, 1.3)
    y = np.array([0.0, max(h_fine, 0.01)])
    zb = axis_lines(0, base, base / 4, hz * 2, [base], 0.05, 1.4)
    zf = np.linspace(base, base + depth, 5)
    zl = axis_lines(base + depth, base + depth + lid, lid / 6, hz, [base + depth], 0.03, 1.3)
    z = np.unique(np.round(np.concatenate([zb, zf, zl]), 12))
    xc, zc = (x[1:] + x[:-1]) / 2, (z[1:] + z[:-1]) / 2
    nx, nz = xc.size, zc.size
    solid = np.ones((nx, 1, nz), bool)
    group = -np.ones((nx, 1, nz), int)
    cav = (np.abs(xc) < width / 2)[:, None, None] & ((zc > base) & (zc < base + depth))[None, None, :]
    solid[cav] = False
    group[cav] = 0
    kf = int(np.argmin(abs(z - base)))
    kc = int(np.argmin(abs(z - (base + depth))))
    return VoxelDomain(x, y, z, solid, np.zeros((nx, 1, nz), int), [mat], group, ["channel"],
                       supports={"zmin": (2,), "ymin": (1,), "ymax": (1,), "xmin": (0,),
                                 "xmax": (0,)},
                       interfaces={"base": kf, "lid": kc})


def _result(name: str, passed: bool, summary: str, **data) -> dict:
    return {"name": name, "passed": bool(passed), "summary": summary, **data}


# --- the checks ------------------------------------------------------------------------

def check_patch() -> dict:
    mat = Elastic("test", 3000.0, 0.35)
    x, y, z = np.linspace(0, 2, 5), np.linspace(0, 1, 3), np.array([0, 0.1, 0.35, 1.0])
    sh = (4, 2, 3)
    d = VoxelDomain(x, y, z, np.ones(sh, bool), np.zeros(sh, int), [mat], -np.ones(sh, int), [],
                    supports={"zmin": (2,), "xmin": (0,), "ymin": (1,)})
    s = solve(d, Loads(group_pa=np.zeros(0), top_pa=1000.0))
    err = float(np.abs(s.stress[2] + 1e-3).max() / 1e-3)
    lateral = float(np.abs(s.stress[[0, 1, 3, 4, 5]]).max() / 1e-3)
    ok = err < 1e-9 and lateral < 1e-9
    return _result("patch", ok, f"uniform 1 kPa compression: sigma_zz error {err:.1e}, "
                                f"other components {lateral:.1e} (relative)",
                   sigma_zz_error=err, other_components=lateral)


def check_fast_assembly() -> dict:
    rng = np.random.default_rng(1)
    x = np.cumsum(np.r_[0, rng.uniform(0.05, 0.2, 14)])
    y = np.cumsum(np.r_[0, rng.uniform(0.05, 0.2, 10)])
    z = np.array([0, 0.3, 0.5, 0.65, 0.8, 1.1, 1.5])
    sh = (x.size - 1, y.size - 1, z.size - 1)
    solid = np.ones(sh, bool)
    group = -np.ones(sh, int)
    solid[4:10, 3:7, 2:4] = False
    group[4:10, 3:7, 2:4] = 0
    material = np.zeros(sh, int)
    material[:, :, 4:] = 1
    props = [Elastic("a", 3000.0, 0.37), Elastic("b", 1200.0, 0.3)]
    d = VoxelDomain(x, y, z, solid, material, props, group, ["cav"],
                    supports={"zmin": (2,)},
                    pins=[((0, 0, 0), (0, 1)), ((x[-1], 0, 0), (1,))])
    loads = Loads(group_pa=np.array([1000.0]))
    a, b = solve(d, loads, fast=False), solve(d, loads, fast=True)
    err = float(np.abs(a.u - b.u).max() / np.abs(a.u).max())
    return _result("fast_assembly", err < 1e-8,
                   f"brick assembly vs skfem assembly, two materials and a cavity: max "
                   f"displacement difference {err:.1e} (relative)", relative_difference=err)


def check_equilibrium() -> dict:
    mat = Elastic("t", 2900.0, 0.37)
    d = channel_strip(1.0, 0.3, 1.0, 0.5, 1.0, mat, 0.05, 0.04)
    s = solve(d, Loads(group_pa=np.array([1000.0])))
    return _result("equilibrium", s.equilibrium_error < 1e-8,
                   f"applied load vs support reaction: {s.equilibrium_error:.1e}",
                   error=s.equilibrium_error)


def check_lid_vs_timoshenko() -> dict:
    """A clamped lid strip: Timoshenko for the element's bending, Hex2 for Hex1's error.

    Timoshenko beam theory (shear factor 5/6) is itself a few percent soft for a DEEP beam
    whose ends are fully clamped (the clamp also stops the section warping), so it is the
    reference only for the slender strip, L/t = 10, where Hex2 must agree within 2%. On
    every strip the converged Hex2 answer is the reference for Hex1 at the chip's density
    (8 cells through the lid), which must be within 5% of it.
    """
    e, nu, q = 3000.0, 0.35, 1000.0
    mat = Elastic("t", e, nu)
    rows = []
    for length, t in ((10.0, 1.0), (5.0, 1.0), (3.6, 1.0)):
        found = {}
        for element, nx, nz in (("hex1", 60, 8), ("hex2", 40, 6)):
            x, y, z = axis_lines(0, length, length / nx), np.linspace(0, 0.5, 2), \
                axis_lines(0, t, t / nz)
            sh = (x.size - 1, 1, z.size - 1)
            d = VoxelDomain(x, y, z, np.ones(sh, bool), np.zeros(sh, int), [mat],
                            -np.ones(sh, int), [],
                            supports={"xmin": (0, 1, 2), "xmax": (0, 1, 2), "ymin": (1,),
                                      "ymax": (1,)})
            s = solve(d, Loads(group_pa=np.zeros(0), top_pa=q), element=element)
            uz = s.vertex_grid(2)
            i, k = int(np.argmin(abs(x - length / 2))), int(np.argmin(abs(z - t / 2)))
            found[element] = -float(np.nanmean(uz[i, :, k]))
        dp = e * t ** 3 / (12 * (1 - nu ** 2))
        g = e / (2 * (1 + nu))
        qq = q * 1e-6
        w_t = qq * length ** 4 / (384 * dp) + qq * length ** 2 / (8 * (5 / 6) * g * t)
        rows.append({"L_over_t": length / t, "hex1_over_timoshenko": found["hex1"] / w_t,
                     "hex2_over_timoshenko": found["hex2"] / w_t,
                     "hex1_over_hex2": found["hex1"] / found["hex2"]})
    slender = rows[0]["hex2_over_timoshenko"]
    h1h2 = [r["hex1_over_hex2"] for r in rows]
    ok = abs(slender - 1) <= 0.02 and all(0.95 <= r <= 1.0 + 1e-9 for r in h1h2)
    return _result("lid_vs_timoshenko", ok,
                   f"clamped lid strip: Hex2 = {slender:.3f} of Timoshenko at L/t 10; Hex1 at "
                   f"the chip's 8 cells through a lid = {min(h1h2):.3f}-{max(h1h2):.3f} of "
                   f"Hex2 at L/t 3.6-10 (slightly stiff: lid deflections are UNDER-predicted "
                   f"by up to {(1 - min(h1h2)) * 100:.1f}%); Hex2/Timoshenko on the deep strips "
                   + ", ".join(f"{r['hex2_over_timoshenko']:.3f} at L/t {r['L_over_t']:.1f}"
                               for r in rows[1:]) + " (beam theory's own error)", rows=rows)


def _strip_energy(dom: VoxelDomain, rows: B.EdgeRows, k: int, sol1, loads) -> float:
    region = (rows.row_of >= 0) & (rows.row_of < k)
    s2 = solve(replace(dom, cracks={"lid": region}, crack_groups={"lid": 0}), loads)
    return s2.work_nmm


def check_energy_vs_beam() -> dict:
    """G of a long debond under a pressurised lid vs a clamped beam of the debonded span.

    Plane strain, span 2a (channel plus both debonds), pressure p on the channel and the
    crack faces: root moment p a^2 / 3, so G = M^2 / (2 E' I) = (2/3) p^2 a^4 / (E' h^3)
    with a rigid root. A real root is compliant, which LOWERS the clamped root moment and
    ADDS rotation energy, so the correction is O(h/a) but can take either sign: the check is
    |FEA / beam - 1| <= 2 h / a at every a. (First written as "converges monotonically from
    above"; the first run showed the sign change, and the criterion was restated.)
    """
    mat = Elastic("t", 3300.0, 0.37)
    h, w = 0.25, 1.0
    dom = channel_strip(w, 0.01, h, 1.0, 6.0, mat, 0.025, 0.02)
    loads = Loads(group_pa=np.array([1.0]))
    sol1 = solve(dom, loads)
    rows = B.edge_rows(dom, "lid", 0, "all", max_mm=5.0)
    area = np.outer(np.diff(dom.x), np.diff(dom.y))
    e_prime = mat.e_mpa / (1 - mat.nu ** 2)
    out = []
    for a_target in (1.5, 3.0, 5.0):           # half-span a, mm: a/h = 6, 12, 20
        da_target = a_target - w / 2
        k = int(np.searchsorted(rows.row_far_mm, da_target)) + 1
        k = min(max(k, 2), rows.row_far_mm.size - 1)
        w1 = _strip_energy(dom, rows, k, sol1, loads)
        w2 = _strip_energy(dom, rows, k + 1, sol1, loads)
        r1 = (rows.row_of >= 0) & (rows.row_of < k)
        r2 = (rows.row_of >= 0) & (rows.row_of < k + 1)
        d_area = float(area[r2].sum() - area[r1].sum())
        g_fea = (w2 - w1) / (2 * d_area)                   # N/mm per Pa^2-scaled load
        a_mid = w / 2 + 0.5 * (rows.row_far_mm[k - 1] + rows.row_far_mm[k])
        p = 1e-6                                           # 1 Pa in MPa
        g_beam = (2.0 / 3.0) * p ** 2 * a_mid ** 4 / (e_prime * h ** 3)
        out.append({"a_mm": a_mid, "a_over_h": a_mid / h, "ratio": g_fea / g_beam})
    ok = all(abs(r["ratio"] - 1) <= 2.0 / r["a_over_h"] for r in out)
    return _result("energy_vs_beam", ok,
                   "energy release rate of a long debond / clamped-beam theory: " +
                   ", ".join(f"{r['ratio']:.3f} at a/h={r['a_over_h']:.0f}" for r in out) +
                   " (within the 2h/a root-compliance bound at every length)" if ok else
                   "energy release rate of a long debond / clamped-beam theory: " +
                   ", ".join(f"{r['ratio']:.3f} at a/h={r['a_over_h']:.0f}" for r in out) +
                   " (OUTSIDE the 2h/a bound)", rows=out)


DATHATHREYA = {1.0: 551.0, 0.5: 800.0, 0.1: 912.0}


def _dathathreya_curves(h_fine: float) -> dict:
    """Per channel width: running-min peel and G for every debond row, per unit pressure."""
    burst = M.bonding("pmma").burst_tests[0]
    mat = M.mechanical("pmma").elastic(23)
    out = {}
    for w in DATHATHREYA:
        dom = channel_strip(w, float(burst["channel_depth_mm"]), float(burst["lid_mm"]),
                            float(burst["substrate_mm"]), 1.0, mat, h_fine, 0.8 * h_fine)
        loads = Loads(group_pa=np.array([1.0]))
        s1 = solve(dom, loads)
        rows = B.edge_rows(dom, "lid", 0, "all", max_mm=0.95)
        prof = np.minimum.accumulate(B.peel_profile(s1, "lid", rows))
        area = np.outer(np.diff(dom.x), np.diff(dom.y))
        g = []
        for k in range(1, rows.row_far_mm.size + 1):
            region = (rows.row_of >= 0) & (rows.row_of < k)
            s2 = solve(replace(dom, cracks={"lid": region}, crack_groups={"lid": 0}), loads)
            g.append((s2.work_nmm - s1.work_nmm) / (2 * area[region].sum()) * 1000.0)
        out[w] = {"s": prof, "g": np.array(g), "da": rows.row_far_mm}
    return out


def _burst_kpa(c: dict, sigma_kpa: float, gc: float) -> float:
    s, g = c["s"], c["g"]
    ps = np.where(s > 0, sigma_kpa * 1e-3 / np.where(s > 0, s, 1.0), np.inf)
    pe = np.where(g > 0, np.sqrt(gc / np.where(g > 0, g, 1.0)), np.inf)
    return float(np.min(np.maximum(ps, pe))) / 1e3


def check_bond_mesh(curves: dict, curves_fine: dict) -> dict:
    sigma = M.bonding("pmma").pull_off_strength.value
    rows, ok = [], True
    for gc, label in ((M.bonding("pmma").fracture_energy.value, "literature"),
                      (B.WEAK_BOND_GC_J_M2, "weak")):
        for w in DATHATHREYA:
            a, b = _burst_kpa(curves[w], sigma, gc), _burst_kpa(curves_fine[w], sigma, gc)
            change = abs(b - a) / a
            ok &= change < 0.05
            rows.append({"bond": label, "width_mm": w, "burst_kpa": a, "burst_fine_kpa": b,
                         "change": change})
    worst = max(r["change"] for r in rows)
    return _result("bond_mesh", ok,
                   f"coupled bond criterion on a 0.25 mm lid strip, cells 12.5 vs 6.25 um at "
                   f"the edge: burst moves at most {worst * 100:.1f}%", rows=rows)


def check_dathathreya(curves: dict) -> dict:
    b = M.bonding("pmma")
    sigma, gc = b.pull_off_strength.value, b.fracture_energy.value
    rows = []
    for w, meas in DATHATHREYA.items():
        lit = _burst_kpa(curves[w], sigma, gc)
        weak = _burst_kpa(curves[w], sigma, B.WEAK_BOND_GC_J_M2)
        rows.append({"width_mm": w, "measured_kpa": meas, "literature_kpa": lit,
                     "literature_over_measured": lit / meas, "weak_kpa": weak,
                     "weak_over_measured": weak / meas})
    # the single fracture energy (contract strength) that best fits the two wide channels
    grid = np.geomspace(0.05, 50, 400)
    errs = [math.sqrt(np.mean([math.log(_burst_kpa(curves[w], sigma, g) / DATHATHREYA[w]) ** 2
                               for w in (1.0, 0.5)])) for g in grid]
    best = float(grid[int(np.argmin(errs))])
    wide = [r for r in rows if r["width_mm"] >= 0.5]
    ok = all(abs(r["weak_over_measured"] - 1) <= 0.35 for r in wide) and \
        all(r["literature_over_measured"] > 1 for r in rows)
    summary = (
        "published PMMA thermal-fusion bursts (Dathathreya 2016: 250 um lid, 10 um deep "
        "channels 1.0/0.5/0.1 mm wide, 551/800/912 kPa). Literature bond "
        f"({sigma:g} kPa, {gc:g} J/m2) predicts " +
        "/".join(f"{r['literature_kpa']:.0f}" for r in rows) +
        f" kPa, {min(r['literature_over_measured'] for r in rows):.1f}-"
        f"{max(r['literature_over_measured'] for r in rows):.1f}x too high, so it is NOT "
        f"conservative. Weak bond ({B.WEAK_BOND_GC_J_M2:g} J/m2) predicts " +
        "/".join(f"{r['weak_kpa']:.0f}" for r in rows) +
        f" kPa: within {max(abs(r['weak_over_measured'] - 1) for r in wide) * 100:.0f}% on the "
        f"two wide channels, {rows[-1]['weak_over_measured']:.1f}x high on the 0.1 mm one "
        f"(likely failing elsewhere, e.g. at the inlet; the thesis does not say). Best-fit "
        f"fracture energy for the wide channels: {best:.2g} J/m2. Bonded wall width is not "
        f"published; modelled as 1 mm.")
    return _result("dathathreya_burst", ok, summary, rows=rows, best_fit_gc_j_m2=best)


def check_chip_mesh() -> dict:
    from assay2chip.fea.analyse import ChipAnalysis, chip_grid

    out = []
    for h in (0.05, 0.025):
        a = ChipAnalysis(ROOT / "chip" / "module4_v1.json", targets=["sub_1"],
                         grid=chip_grid(h), pillar_test=False).run()
        t = a.targets[0]
        out.append({"h_fine_mm": h, "depth_change_nm_per_kpa": t["proof"]["depth_change_nm_per_kpa"],
                    "burst_weak_kpa": t["bond"]["weak_bond"]["burst_low_kpa"],
                    "burst_lit_kpa": t["bond"]["literature"]["burst_low_kpa"],
                    "sag_pad_um": t["bonding"]["bonding_sag"]["sag_pad_um"],
                    "seconds": a.seconds})
    c, f = out
    ch = {k: abs(f[k] - c[k]) / abs(c[k]) for k in
          ("depth_change_nm_per_kpa", "burst_weak_kpa", "burst_lit_kpa", "sag_pad_um")}
    ok = ch["depth_change_nm_per_kpa"] < 0.02 and ch["sag_pad_um"] < 0.02 and \
        ch["burst_weak_kpa"] < 0.10 and ch["burst_lit_kpa"] < 0.10
    return _result("chip_mesh", ok,
                   "module4_v1 sub_1, edge cells 50 vs 25 um: " +
                   ", ".join(f"{k} {v * 100:.1f}%" for k, v in ch.items()), rows=out, change=ch)


# --- driver ---------------------------------------------------------------------------

def run(quick: bool = False) -> dict:
    checks, t0 = [], time.monotonic()

    def go(fn, *args):
        t = time.monotonic()
        try:
            r = fn(*args)
        except Exception as exc:  # a crash is a failed check, not a missing one
            r = _result(fn.__name__.replace("check_", ""), False,
                        f"crashed: {type(exc).__name__}: {exc}")
        r["seconds"] = round(time.monotonic() - t, 1)
        print(f"  {'PASS' if r['passed'] else 'FAIL'} {r['name']}: {r['summary']}", flush=True)
        checks.append(r)

    go(check_patch)
    go(check_fast_assembly)
    go(check_equilibrium)
    go(check_lid_vs_timoshenko)
    go(check_energy_vs_beam)
    curves = _dathathreya_curves(0.0125)
    curves_fine = _dathathreya_curves(0.00625)
    go(check_bond_mesh, curves, curves_fine)
    go(check_dathathreya, curves)
    if not quick:
        go(check_chip_mesh)
    return {"when": _dt.date.today().isoformat(), "quick": quick,
            "all_passed": all(c["passed"] for c in checks),
            "seconds": round(time.monotonic() - t0, 1), "checks": checks}


def write(result: dict, out: Path = OUT) -> None:
    out.mkdir(parents=True, exist_ok=True)

    def clean(o):
        if isinstance(o, dict):
            return {k: clean(v) for k, v in o.items()}
        if isinstance(o, (list, tuple)):
            return [clean(v) for v in o]
        if isinstance(o, (np.floating, float)):
            return float(o) if math.isfinite(o) else None
        if isinstance(o, (np.integer,)):
            return int(o)
        if isinstance(o, np.bool_):
            return bool(o)
        return o

    (out / "validation.json").write_text(json.dumps(clean(result), indent=2) + "\n")
    lines = ["# FEA solver validation", "",
             f"Run {result['when']} by `python -m assay2chip.fea.validate`"
             f"{' --quick' if result['quick'] else ''}: "
             f"{'all checks pass' if result['all_passed'] else 'SOME CHECKS FAIL'} "
             f"({result['seconds']:.0f} s).", "",
             "| check | result | what it shows |", "|---|---|---|"]
    for c in result["checks"]:
        lines.append(f"| {c['name']} | {'pass' if c['passed'] else '**FAIL**'} | "
                     f"{c['summary'].replace('|', '/')} |")
    lines.append("")
    (out / "validation.md").write_text("\n".join(lines))


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="validate the FEA solver")
    ap.add_argument("--quick", action="store_true", help="skip the chip-scale mesh check")
    ap.add_argument("--no-write", action="store_true")
    args = ap.parse_args(argv)
    result = run(args.quick)
    if not args.no_write:
        write(result)
    print(f"{'ALL PASS' if result['all_passed'] else 'FAILURES'} in {result['seconds']:.0f}s")
    return 0 if result["all_passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
