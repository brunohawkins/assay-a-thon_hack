"""contracts/materials.json -> elastic properties and bond data, never a copied number.

Every value the FEA uses comes from a material's nested `mechanical` and `bonding` blocks,
with the status the contract gives it (VERIFIED, UNVERIFIED or ASSUMPTION). A material or
a property the contract does not have is returned as None with the reason, so the analysis
can say "unchecked" instead of inventing a default.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import numpy as np

from .solid import Elastic

ROOT = Path(__file__).resolve().parents[2]
MATERIALS_PATH = ROOT / "contracts" / "materials.json"


class MaterialError(KeyError):
    """A layer's material is not in contracts/materials.json, or lacks a property."""


def load(path: Path | None = None) -> dict:
    data = json.loads((path or MATERIALS_PATH).read_text())
    return data.get("materials", data)


def resolve(name: str, materials: dict | None = None) -> tuple[str, dict]:
    """(material id, entry) for a chip layer's `material`, by id or alias."""
    mats = materials if materials is not None else load()
    key = str(name or "").strip().lower()
    for mid, entry in mats.items():
        aliases = {str(mid).lower()} | {str(a).lower() for a in entry.get("aliases", [])}
        if key in aliases:
            return mid, entry
    raise MaterialError(f"material {name!r} is not in contracts/materials.json by id or alias")


@dataclass(frozen=True)
class Quantity:
    """One sourced number."""

    value: float
    units: str
    source: str
    status: str
    note: str = ""

    @property
    def verified(self) -> bool:
        return self.status == "VERIFIED"


def _quantity(entry: Any) -> Quantity | None:
    if not isinstance(entry, dict) or entry.get("value") is None:
        return None
    return Quantity(float(entry["value"]), str(entry.get("units", "")),
                    str(entry.get("source", "")), str(entry.get("status", "")),
                    str(entry.get("note", "")))


@dataclass
class Mechanical:
    """Elastic properties and strength of one material, with their provenance."""

    material: str
    youngs_modulus: Quantity
    poisson_ratio: Quantity
    tensile_strength: Quantity | None
    design_stress: Quantity | None
    craze_stress_alcohol: Quantity | None
    modulus_points: list[tuple[float, float]] = field(default_factory=list)
    modulus_source: str = ""
    modulus_status: str = ""

    def modulus_at(self, temp_c: float | None) -> tuple[float, str]:
        """E at a temperature (MPa) and how it was obtained.

        Linear interpolation in the contract's modulus-vs-temperature table; at or below
        its first point, the room-temperature datasheet value. Above its last point the
        material is not characterised and this raises: it must not be extrapolated.
        """
        e_rt = self.youngs_modulus.value
        if temp_c is None or not self.modulus_points or temp_c <= self.modulus_points[0][0]:
            return e_rt, f"room-temperature datasheet value ({self.youngs_modulus.status})"
        ts = np.array([p[0] for p in self.modulus_points], dtype=float)
        es = np.array([p[1] for p in self.modulus_points], dtype=float)
        if temp_c > ts[-1] + 1e-9:
            raise MaterialError(
                f"{self.material}: no modulus above {ts[-1]:g} C in contracts/materials.json "
                f"(asked for {temp_c:g} C)")
        # scale the table so its first point matches the datasheet modulus: the tables
        # come from different sheets than the room-temperature value
        scale = e_rt / es[0]
        e = float(np.interp(temp_c, ts, es)) * scale
        return e, (f"{self.material} modulus-vs-temperature table at {temp_c:g} C "
                   f"({self.modulus_status}), scaled to the datasheet value at {ts[0]:g} C")

    def elastic(self, temp_c: float | None = None) -> Elastic:
        e, how = self.modulus_at(temp_c)
        return Elastic(self.material, e, self.poisson_ratio.value, temp_c, how)

    @property
    def allowable_stress(self) -> Quantity | None:
        return self.design_stress or self.tensile_strength


def mechanical(name: str, materials: dict | None = None) -> Mechanical:
    mid, entry = resolve(name, materials)
    mech = entry.get("mechanical")
    if not isinstance(mech, dict):
        raise MaterialError(f"{mid}: no `mechanical` block in contracts/materials.json")
    e, nu = _quantity(mech.get("youngs_modulus_mpa")), _quantity(mech.get("poisson_ratio"))
    if e is None or nu is None:
        raise MaterialError(f"{mid}: Young's modulus or Poisson's ratio missing")
    table = mech.get("modulus_vs_temperature_mpa") or {}
    points = [(float(t), float(v)) for t, v in table.get("points", [])]
    return Mechanical(mid, e, nu, _quantity(mech.get("tensile_strength_mpa")),
                      _quantity(mech.get("design_stress_mpa")),
                      _quantity(mech.get("craze_stress_alcohol_mpa")),
                      sorted(points), str(table.get("source", "")),
                      str(table.get("status", "")))


@dataclass
class Bonding:
    """What the contract knows about one material's bond, and what it does not."""

    material: str
    method: str
    pull_off_strength: Quantity | None
    fracture_energy: Quantity | None
    bonding_temp: Quantity | None
    bonding_pressure: Quantity | None
    burst_tests: list[dict]
    note: str

    @property
    def any_strength(self) -> bool:
        return self.pull_off_strength is not None or self.fracture_energy is not None


def bonding(name: str, materials: dict | None = None) -> Bonding:
    mid, entry = resolve(name, materials)
    b = entry.get("bonding")
    if not isinstance(b, dict):
        return Bonding(mid, "", None, None, None, None, [],
                       "no `bonding` block in contracts/materials.json")
    return Bonding(mid, str(b.get("method", "")), _quantity(b.get("pull_off_strength_kpa")),
                   _quantity(b.get("fracture_energy_j_m2")), _quantity(b.get("bonding_temp_c")),
                   _quantity(b.get("bonding_pressure_mpa")), list(b.get("burst_tests") or []),
                   str(b.get("note", "")))


def glass_transition_c(name: str, materials: dict | None = None) -> float | None:
    _mid, entry = resolve(name, materials)
    tg = entry.get("glass_transition_c")
    return float(tg) if tg is not None else None
