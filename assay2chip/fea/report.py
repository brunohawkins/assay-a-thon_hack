"""Markdown for one chip's FEA, and a one-table summary across chips."""

from __future__ import annotations

import math
from typing import Any

SEV_ORDER = {"blocker": 0, "high": 1, "medium": 2, "low": 3}


def _kpa(v: float | None) -> str:
    if v is None or not math.isfinite(v):
        return "-"
    if v >= 1000:
        return f"{v / 1000:.3g} MPa"
    if v >= 1:
        return f"{v:.3g} kPa"
    return f"{v * 1000:.3g} Pa"


def validation_line(validation: dict | None) -> str:
    if not validation:
        return ("**Solver validation: NOT RUN in this checkout.** Run "
                "`python -m assay2chip.fea.validate` before trusting any number below.")
    checks = validation.get("checks", [])
    failed = [c["name"] for c in checks if not c.get("passed")]
    when = validation.get("when", "")
    if failed:
        return (f"**Solver validation FAILED** ({when}): {', '.join(failed)}. Treat every "
                f"number below as untrusted.")
    return (f"Solver validation: all {len(checks)} checks pass ({when}); see "
            f"`docs/fea/validation.md`.")


def chip_markdown(d: dict, validation: dict | None, figures: list[str]) -> str:
    lines = [f"# FEA: {d['chip_id']}", "", validation_line(validation), ""]
    if d.get("stack"):
        lines.append("Stack: " + ", ".join(f"{l['role']} {l['thickness_mm']:g} mm "
                                            f"{l['material']}" for l in d["stack"]))
    loads = d.get("loads") or {}
    if loads:
        cfd = (f"{loads.get('n_scenarios')} CFD scenarios; chip peak "
               f"{_kpa(loads.get('chip_peak_kpa'))}" if loads.get("n_scenarios")
               else "no CFD operating pressures (see the gaps below)")
        lines.append(f"Protocol: `{_short(loads.get('protocol'))}`, {cfd}; hottest step "
                     f"{loads.get('max_temp_c')} C; solvents: "
                     f"{', '.join(loads.get('solvents') or []) or 'none'}.")
    if d.get("demo_drive_kpa"):
        lines.append(f"Demo drive ceiling (contract placeholder): {_kpa(d['demo_drive_kpa'])}.")
    lines.append("")
    fnd = sorted(d.get("findings", []), key=lambda f: SEV_ORDER.get(f["severity"], 9))
    lines.append(f"## Findings ({len(fnd)})")
    lines.append("")
    if not fnd:
        lines.append("None: every check below passed.")
    for f in fnd:
        flag = " (rests on an assumption)" if f.get("assumption") else ""
        lines.append(f"- **{f['severity']}** `{f['class']}` {f.get('feature_id') or ''}: "
                     f"{f['message']}{flag}")
    lines.append("")
    for t in d.get("targets", []):
        lines.append(f"## {t['feature_id']} ({t['block']}, span {t['span_mm']:.3g} x "
                     f"{t['span_long_mm']:.3g} mm, lid {t['lid_mm']:g} mm, depth "
                     f"{t['depth_mm'] * 1e3:.0f} um)")
        lines.append("")
        g, p = t["grid"], t["proof"]
        lines.append(f"Window {[round(v, 2) for v in t['window_mm']]} mm, "
                     f"{g['solid_cells']} solid cells, h {g['h_fine_mm']:g}-{g['h_coarse_mm']:.3g} "
                     f"mm, {p['n_dofs']} DOF; {p['solver']}; force balance "
                     f"{p['equilibrium_error']:.1e}. Operating E at {t['operating_temp_c']:g} C: "
                     f"{t['E_operating_mpa']['lid']:.0f} MPa (lid).")
        lines.append("")
        lines.append("| check | status | detail |")
        lines.append("|---|---|---|")
        for c in t["checks"]:
            detail = (c.get("message") or c.get("why") or "").replace("|", "/")
            lines.append(f"| {c['check']} | {c['status']} | {detail} |")
        lines.append("")
        b = t.get("bond")
        if b:
            lines.append("Bond, coupled criterion (debond length at burst, solves):")
            for key in ("literature", "weak_bond"):
                r = b[key]
                lines.append(f"- {key.replace('_', ' ')}: {_kpa(r['burst_low_kpa'])} to "
                             f"{_kpa(r['burst_kpa'])} at {r['debond_at_burst_um']:.0f} um "
                             f"({r['strength_kpa']:g} kPa, {r['fracture_energy_j_m2']:g} J/m2; "
                             f"bracketed {r['bracketed']})")
            lines.append("")
        for name in [f for f in figures if f.startswith(t["feature_id"] + "_")]:
            lines.append(f"![{name}](figures/{name})")
        lines.append("")
    if d.get("assumptions"):
        lines.append("## Assumptions and gaps")
        lines.append("")
        lines += [f"- {a}" for a in d["assumptions"]]
        lines.append("")
    if d.get("unrepresented"):
        lines.append("## Not represented in the solid")
        lines.append("")
        lines += [f"- {u.get('feature_id')}: {u.get('what')} ({u.get('effect', u.get('why', ''))})"
                  for u in d["unrepresented"]]
        lines.append("")
    lines.append(f"Run time {d.get('seconds', 0):.0f} s.")
    return "\n".join(lines) + "\n"


def _short(path: Any) -> str:
    s = str(path or "")
    i = s.find("protocols/")
    return s[i:] if i >= 0 else s


def summary_rows(results: list[dict]) -> list[dict]:
    rows = []
    for d in results:
        def worst_for(fid: str | None) -> str:
            # a target's own findings and the chip-wide ones (no feature)
            sev = [SEV_ORDER.get(f["severity"], 9) for f in d.get("findings", [])
                   if fid is None or not f.get("feature_id") or f.get("feature_id") == fid]
            w = min(sev, default=9)
            return next((k for k, v in SEV_ORDER.items() if v == w), "none")

        for t in d.get("targets", []) or [None]:
            row: dict[str, Any] = {"chip": d["chip_id"],
                                   "worst": worst_for(t["feature_id"] if t else None)}
            if t is None:
                row["target"] = "-"
                row["note"] = "; ".join(f["message"][:120] for f in d.get("findings", []))
                rows.append(row)
                continue
            row.update({"target": t["feature_id"], "span_mm": t["span_mm"], "lid_mm": t["lid_mm"],
                        "depth_um": t["depth_mm"] * 1e3,
                        "op_peak_kpa": t.get("operating_peak_kpa")})
            b = t.get("bond")
            if b:
                row["burst_weak_kpa"] = b["weak_bond"]["burst_low_kpa"]
                row["burst_lit_kpa"] = b["literature"]["burst_low_kpa"]
            else:
                row["burst_weak_kpa"] = row["burst_lit_kpa"] = None
            sag = (t.get("bonding") or {}).get("bonding_sag")
            row["sag_pad_pct"] = sag["fraction_of_depth_pad"] * 100 if sag else None
            row["sag_rigid_um"] = sag["sag_rigid_um"] if sag else None
            for key, rec in (t.get("bonding") or {}).items():
                if key.startswith("bonding_sag_pillars_"):
                    row[key.replace("bonding_sag_", "sag_pct_")] = rec["fraction_of_depth_pad"] * 100
            row["depth_change_drive_pct"] = next(
                (c["at_drive"] * 100 for c in t["checks"] if c["check"] == "rigid_wall"
                 and c.get("at_drive") is not None), None)
            rows.append(row)
    return rows


def summary_markdown(results: list[dict], validation: dict | None) -> str:
    rows = summary_rows(results)
    out = ["# FEA summary: does each chip hold together?", "", validation_line(validation), "",
           "Burst = lid-bond burst pressure by the coupled stress-and-energy criterion "
           "(assay2chip/fea/bond.py), lower end of its bracket. **Weak bond** uses a fracture "
           "energy of 1 J/m2, which reproduces the only published thermal-fusion burst series; "
           "**literature** uses the contract's pull-off strength and crack-opening energy. Sag "
           "= elastic lid sag into the cavity under the bonding press with a compliant pad, as "
           "a share of the cavity depth (a LOWER bound near Tg, where the polymer creeps).",
           "",
           "| chip | target | span mm | lid mm | depth um | protocol peak | burst, weak bond | "
           "burst, literature | bonding sag (pad) | rigid platen sag | depth change at 20 kPa | "
           "worst finding |",
           "|---|---|---|---|---|---|---|---|---|---|---|---|"]
    for r in rows:
        if r.get("target") == "-":
            out.append(f"| {r['chip']} | - | | | | | | | | | | {r['worst']}: {r.get('note', '')} |")
            continue
        if r.get("sag_pad_pct") is None:
            sag = "-"
        elif r["sag_pad_pct"] >= 100:
            sag = f"reaches the floor ({r['sag_pad_pct'] / 100:.3g}x depth, elastic)"
        else:
            sag = f"{r['sag_pad_pct']:.3g}%"
        pill = [f"{k.replace('sag_pct_pillars_', '')} pitch {v:.3g}%" for k, v in r.items()
                if k.startswith("sag_pct_pillars_")]
        if pill:
            sag += " (pillars: " + ", ".join(pill) + ")"
        out.append(
            f"| {r['chip']} | {r['target']} | {r['span_mm']:.3g} | {r['lid_mm']:g} | "
            f"{r['depth_um']:.0f} | {_kpa(r.get('op_peak_kpa'))} | {_kpa(r.get('burst_weak_kpa'))} | "
            f"{_kpa(r.get('burst_lit_kpa'))} | {sag} | "
            f"{(str(round(r['sag_rigid_um'], 2)) + ' um') if r.get('sag_rigid_um') is not None else '-'} | "
            f"{(format(r['depth_change_drive_pct'], '.2g') + '%') if r.get('depth_change_drive_pct') is not None else '-'} | "
            f"{r['worst']} |")
    out.append("")
    return "\n".join(out) + "\n"
