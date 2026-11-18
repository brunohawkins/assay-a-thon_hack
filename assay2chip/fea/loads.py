"""What the chip is asked to carry: pressures from the CFD, temperatures and solvents from
the protocol, the press from the bonding recipe, and the contract's design pressures.

NO NEW FLOW MODEL. Operating pressures are the reduced-order CFD's own answer
(`assay2chip.cfd`: scenario -> mesh -> solve), taken as the ENVELOPE over every protocol
step and worst case: for each feature, the highest gauge pressure any step puts on it.
The structural solve then puts every cavity in its window at the target's peak at once,
which is conservative twice over (the peaks of different steps never coincide, and the
pressure falls along the network).

The pressures the protocol asks for are tiny (tens of pascals on the repo's chips), so the
loads that can break a chip are the ones it meets outside a protocol step:

  * the DEMO DRIVE ceiling, `demo.max_drive_pressure_kpa` (20 kPa), which the contract
    itself calls a placeholder for "how much pressure the bonded seal will take";
  * a BLOCKED LINE, where a syringe pump keeps pushing into a closed outlet until something
    gives; that pressure is set by the pump, not the chip, and is judged against the burst;
  * the BONDING PRESS, which loads the lid at the bonding temperature, where the polymer is
    softest.
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path

from assay2chip.lib import contracts

ROOT = Path(__file__).resolve().parents[2]
ROOM_C = 23.0
#: Seconds the reduced CFD may take to produce operating pressures. The full 96-well plate
#: (module1_target_v1: 242 steps, 63 chambers) takes over an hour; past the budget the
#: operating pressure is reported unknown and the chip is judged on the design pressures.
CFD_BUDGET_S = 900
#: Reagent classes whose names say they are organic solvents or alcohols. A protocol's
#: reagents are GENERIC CLASSES (CONFIDENTIALITY.md), so this matches on words, not products.
SOLVENT_WORDS = ("alcohol", "ethanol", "isopropanol", "methanol", "organic", "volatile",
                 "solvent", "acetonitrile")


@dataclass
class OperatingLoads:
    """The envelope of the protocol's pressures, per feature, and its temperatures."""

    chip_id: str
    protocol_path: str | None
    peak_pa: dict[str, float] = field(default_factory=dict)
    peak_step: dict[str, str] = field(default_factory=dict)
    max_temp_c: float = ROOM_C
    min_temp_c: float = ROOM_C
    hot_step: str | None = None
    solvents: list[str] = field(default_factory=list)
    n_scenarios: int = 0
    gaps: list[str] = field(default_factory=list)
    seconds: float = 0.0

    def peak_for(self, feature_ids: list[str]) -> tuple[float, str | None]:
        best, step = 0.0, None
        for fid in feature_ids:
            p = self.peak_pa.get(fid, 0.0)
            if p > best:
                best, step = p, self.peak_step.get(fid)
        return best, step

    @property
    def chip_peak_pa(self) -> float:
        return max(self.peak_pa.values(), default=0.0)

    def to_dict(self) -> dict:
        top = sorted(self.peak_pa.items(), key=lambda kv: -kv[1])[:8]
        return {"protocol": self.protocol_path, "n_scenarios": self.n_scenarios,
                "chip_peak_kpa": self.chip_peak_pa / 1e3,
                "top_features_kpa": {k: v / 1e3 for k, v in top},
                "max_temp_c": self.max_temp_c, "min_temp_c": self.min_temp_c,
                "hot_step": self.hot_step, "solvents": list(self.solvents),
                "gaps": list(self.gaps), "seconds": round(self.seconds, 1)}


def _temperatures(protocol: dict) -> tuple[float, float, str | None]:
    temps = []
    for step in protocol.get("steps", []):
        t = step.get("temp_c")
        if isinstance(t, (int, float)) and math.isfinite(t):
            temps.append((float(t), str(step.get("step", ""))))
    if not temps:
        return ROOM_C, ROOM_C, None
    hot = max(temps)
    return max(hot[0], ROOM_C), min(t for t, _ in temps), hot[1]


def _solvents(protocol: dict) -> list[str]:
    found = set()
    for step in protocol.get("steps", []):
        names = [step.get("reagent")] + list(step.get("reagents") or [])
        for name in names:
            if isinstance(name, str) and any(w in name.lower() for w in SOLVENT_WORDS):
                found.add(name)
    return sorted(found)


def protocol_path_for(chip_id: str) -> Path | None:
    """The protocol the CFD would run this chip with (`cfd.run.protocol_for`)."""
    try:
        from assay2chip.cfd import run as cfd_run
        path, _how = cfd_run.protocol_for(chip_id)
    except Exception:
        path = None
    if path is None:
        direct = ROOT / "protocols" / f"{chip_id}.json"
        path = direct if direct.exists() else None
    if path is None:
        # the other direction: the protocol whose chip, by the CFD's own pairing rule
        # (`cfd.scenario.chip_for_protocol`), is this one
        try:
            from assay2chip.cfd import scenario as cscen
            chips = cscen.load_chips(ROOT / "chip")
            for cand in sorted((ROOT / "protocols").glob("*.json")):
                if cand.name.startswith("pipeline_"):
                    continue
                proto = json.loads(cand.read_text())
                if isinstance(proto, dict) and proto.get("steps") and \
                        cscen.chip_for_protocol(proto, chips)[0] == chip_id:
                    path = cand
                    break
        except Exception:
            path = None
    return Path(path) if path is not None else None


class _CfdTimeout(BaseException):
    """The CFD overran its budget. A BaseException so no `except Exception` inside the
    CFD can swallow it (the same choice as cfd/run.py SiblingTimeout)."""


def _with_budget(budget_s: float | None, fn, *args):
    import signal
    import threading

    if not budget_s or threading.current_thread() is not threading.main_thread() or \
            not hasattr(signal, "SIGALRM"):
        return fn(*args)

    def _alarm(_signum, _frame):
        raise _CfdTimeout()

    old = signal.signal(signal.SIGALRM, _alarm)
    signal.alarm(int(math.ceil(budget_s)))
    try:
        return fn(*args)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)


def operating_loads(chip_path: Path | str, protocol_path: Path | str | None = None,
                    budget_s: float | None = CFD_BUDGET_S) -> OperatingLoads:
    """Run the reduced-order CFD over every protocol step and keep each feature's peak."""
    import time

    t0 = time.monotonic()
    chip_path = Path(chip_path)
    chip = json.loads(chip_path.read_text())
    chip_id = str(chip.get("id") or chip_path.stem)
    if protocol_path is None:
        protocol_path = protocol_path_for(chip_id)
    out = OperatingLoads(chip_id, str(protocol_path) if protocol_path else None)
    if protocol_path is None:
        out.gaps.append("no protocol: no operating pressure; only the design pressures apply")
        return out
    protocol = json.loads(Path(protocol_path).read_text())
    out.max_temp_c, out.min_temp_c, out.hot_step = _temperatures(protocol)
    out.solvents = _solvents(protocol)
    def _cfd():
        from assay2chip.cfd import mesh as cmesh, scenario as cscen, solve as csolve
        srun = cscen.build_protocol(Path(protocol_path), chip_path)
        records = list(srun.scenarios)
        mesh = cmesh.build_mesh(chip, strict=False)
        return records, mesh, csolve.solve_steps(mesh, [cscen.make_scenario(r) for r in records])

    try:
        records, mesh, fields = _with_budget(budget_s, _cfd)
    except _CfdTimeout:
        out.gaps.append(f"the CFD did not finish within {budget_s:g} s on this chip, so its "
                        f"operating pressures are unknown; the chip is judged on the "
                        f"design pressures (demo drive ceiling) instead")
        out.seconds = time.monotonic() - t0
        return out
    except Exception as exc:  # the CFD's own failure is reported, not hidden
        out.gaps.append(f"the CFD could not solve this protocol ({type(exc).__name__}: "
                        f"{str(exc)[:200]}); operating pressures unknown")
        out.seconds = time.monotonic() - t0
        return out
    feature_of = {n.id: n.feature_id for n in mesh.nodes}
    for rec, fl in zip(records, fields):
        for nid, p in (getattr(fl, "p_pa", None) or {}).items():
            fid = feature_of.get(nid) or ""
            if fid and p is not None and math.isfinite(p) and p > out.peak_pa.get(fid, 0.0):
                out.peak_pa[fid] = float(p)
                out.peak_step[fid] = str(rec.id)
    out.n_scenarios = len(records)
    out.seconds = time.monotonic() - t0
    return out


@dataclass(frozen=True)
class DesignPressure:
    name: str
    pa: float
    source: str
    assumption: bool


def design_pressures() -> list[DesignPressure]:
    """The contract's pressures a chip must hold, each with where it came from."""
    out = []
    for key, name in (("demo.max_drive_pressure_kpa", "demo drive ceiling"),
                      ("capsule.escape_pressure_kpa", "capsule escape pressure")):
        try:
            out.append(DesignPressure(name, float(contracts.param(key)) * 1e3,
                                      f"contracts/parameters.json {key}",
                                      bool(contracts.is_assumption(key))))
        except Exception:
            continue
    return out


def demo_drive_pa() -> DesignPressure | None:
    return next((d for d in design_pressures() if d.name == "demo drive ceiling"), None)


def describe(value_pa: float) -> str:
    """A pressure for a sentence: Pa below 1 kPa, kPa below 1 MPa, then MPa."""
    if not math.isfinite(value_pa):
        return "unbounded"
    if value_pa < 1e3:
        return f"{value_pa:.3g} Pa"
    if value_pa < 1e6:
        return f"{value_pa / 1e3:.3g} kPa"
    return f"{value_pa / 1e6:.3g} MPa"
