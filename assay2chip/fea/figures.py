"""Figures for one chip's FEA: where the lid moves, and where the bond lets go.

Three per target, written next to fea.json:

  <target>_proof.png    lid-over-floor depth change per kPa, in plan, cavities outlined
  <target>_bonding.png  how far the bonding press pushes the lid into the cavities
  <target>_bond.png     the coupled criterion: the pressure each condition needs against
                        debond length, for the literature and the weak bond
"""

from __future__ import annotations

from pathlib import Path

import numpy as np

import matplotlib

matplotlib.use("Agg")
import matplotlib.pyplot as plt  # noqa: E402


def _plan(ax, dom, values, title, units, cmap):
    x, y = dom.x, dom.y
    im = ax.pcolormesh(x, y, values.T, shading="flat", cmap=cmap)
    fluid = dom.meta["fluid_plan"] >= 0
    xc, yc = (x[1:] + x[:-1]) / 2, (y[1:] + y[:-1]) / 2
    ax.contour(xc, yc, fluid.T.astype(float), levels=[0.5], colors="k", linewidths=0.6)
    ax.set_aspect("equal")
    ax.set_xlabel("x (mm)")
    ax.set_ylabel("y (mm)")
    ax.set_title(title, fontsize=9)
    cb = plt.colorbar(im, ax=ax, shrink=0.8)
    cb.set_label(units)


def write_target_figures(analysis, out_dir: Path) -> list[str]:
    out_dir.mkdir(parents=True, exist_ok=True)
    written: list[str] = []
    for tgt in analysis.targets:
        fid = tgt["feature_id"]
        sols = analysis.solutions.get(fid) or {}
        dom, proof = sols.get("domain"), sols.get("proof")
        if dom is None or proof is None:
            continue
        kf, kc = dom.meta["k_floor"], dom.meta["k_ceiling"]

        fig, ax = plt.subplots(figsize=(6.4, 4.2))
        gap = proof.gap_change_mm(kf, kc) * 1e6
        gap = np.where(dom.meta["fluid_plan"] >= 0, gap, np.nan)
        _plan(ax, dom, gap, f"{analysis.chip_id} / {fid}: depth change at 1 kPa on every cavity",
              "nm per kPa", "viridis")
        path = out_dir / f"{fid}_proof.png"
        fig.tight_layout()
        fig.savefig(path, dpi=140)
        plt.close(fig)
        written.append(path.name)

        sag = sols.get("sag")
        rec = (tgt.get("bonding") or {}).get("bonding_sag")
        if sag is not None and rec:
            fig, ax = plt.subplots(figsize=(6.4, 4.2))
            g = -sag.gap_change_mm(kf, kc) * 1e3
            g = np.where(dom.meta["fluid_plan"] >= 0, g, np.nan)
            _plan(ax, dom, g, f"{fid}: lid sag under a {rec['pressure_mpa']:g} MPa compliant pad "
                              f"at {rec['temp_c']:g} C (elastic)", "um into the cavity", "magma")
            path = out_dir / f"{fid}_bonding.png"
            fig.tight_layout()
            fig.savefig(path, dpi=140)
            plt.close(fig)
            written.append(path.name)

        bond = tgt.get("bond")
        if bond:
            fig, ax = plt.subplots(figsize=(6.0, 4.0))
            for key, colour, label in (("literature", "tab:blue", "literature bond"),
                                       ("weak_bond", "tab:red", "weak bond")):
                b = bond[key]
                da = [s["debond_um"] for s in b["samples"]]
                ps = [s["p_stress_kpa"] if s["p_stress_kpa"] is not None else np.nan
                      for s in b["samples"]]
                pe = [s["p_energy_kpa"] if s["p_energy_kpa"] is not None else np.nan
                      for s in b["samples"]]
                ax.plot(da, pe, "o-", color=colour, label=f"energy condition, {label} "
                                                         f"({b['fracture_energy_j_m2']:g} J/m2)")
                ax.plot(da, ps, "s--", color=colour, alpha=0.6,
                        label=f"stress condition ({b['strength_kpa']:g} kPa)")
                ax.axhline(b["burst_kpa"], color=colour, lw=0.8, ls=":")
            ax.set_xscale("log")
            ax.set_yscale("log")
            ax.set_xlabel("debond length from the cavity edge (um)")
            ax.set_ylabel("pressure that meets the condition (kPa)")
            ax.set_title(f"{fid}: coupled criterion, burst where the curves cross", fontsize=9)
            ax.legend(fontsize=6.5)
            fig.tight_layout()
            path = out_dir / f"{fid}_bond.png"
            fig.savefig(path, dpi=140)
            plt.close(fig)
            written.append(path.name)
    return written
