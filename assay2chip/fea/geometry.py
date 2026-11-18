"""chip/<id>.json -> the solid the FEA solves: a layer stack, a plan view, a window.

NO NEW GEOMETRY IMPLEMENTATION. What is fluid in plan comes from `assay2chip.foam.mesh.Plan`,
which itself defers every decision to `assay2chip.cfd.mesh` (foam/README.md). This module
adds only what neither of them needs:

  * THE LAYER STACK. The CFD extrudes the fluid; the FEA needs the solid around it, so the
    base and lid thicknesses and materials come from the spec's `layers`, bottom up.
  * PORT BORES. A port is a hole through the LID above the fluid. The CFD treats it as a
    boundary condition; here it is a missing piece of lid with fluid in it.
  * PORT PADS. When a port declares a `pad`, that square is cut in the fluidic layer under
    the bore (chip_spec `ports[].pad`), exactly as the CAD export cuts it.
  * LID SUPPORT PILLARS, ON REQUEST. A `pillar_array` block says the lid stands on pillars
    but the spec carries no pillar positions, so the CFD meshes it as an open chamber and
    so does this module by default. `pillars=` adds the grid that
    `assay2chip/parts/sizers.py pillars_for_span` would place, so the contract's
    lid-support rule can be TESTED rather than assumed.

Weir crests are not represented: a crest stops short of the lid by its opening, so it
never carries the lid, and treating its footprint as fluid makes the base slightly less
stiff than built (named in `unrepresented`).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable

import numpy as np

from assay2chip.foam import mesh as foam_mesh
from assay2chip.lib import contracts

from .solid import Elastic, SolidError, VoxelDomain, axis_lines

ROLES = ("base", "fluidic", "lid")
#: Fluidic-layer ids used across chip/*.json for the one etched layer.
FLUIDIC_IDS = {"fluidic", "spacer", "channel", "channels", "fluid", "etch"}


class GeometryError(SolidError):
    """A chip spec the FEA cannot turn into a solid."""


@dataclass(frozen=True)
class Layer:
    id: str
    role: str
    material: str
    z0: float
    z1: float

    @property
    def thickness_mm(self) -> float:
        return self.z1 - self.z0


@dataclass
class Stack:
    """Base, fluidic layer and lid, bottom up, with their z extents in mm."""

    layers: list[Layer]
    depth_mm: float
    note: str = ""

    def role(self, role: str) -> Layer:
        for layer in self.layers:
            if layer.role == role:
                return layer
        raise GeometryError(f"no {role} layer in the stack")

    @property
    def base(self) -> Layer:
        return self.role("base")

    @property
    def fluidic(self) -> Layer:
        return self.role("fluidic")

    @property
    def lid(self) -> Layer:
        return self.role("lid")

    @property
    def height_mm(self) -> float:
        return self.layers[-1].z1


def stack_of(chip: dict, depth_mm: float) -> Stack:
    """The spec's three layers as base / fluidic / lid, bottom up.

    The fluidic layer is the one whose id says so or whose thickness is the etch depth.
    A spec that is not exactly base + fluidic + lid is refused rather than guessed.
    """
    raw = [l for l in chip.get("layers") or [] if isinstance(l, dict)]
    if len(raw) != 3:
        raise GeometryError(
            f"{chip.get('id')}: {len(raw)} layers; the FEA models a base, ONE fluidic layer "
            f"and a lid (chip_spec.schema.json), so it needs exactly three")
    fluid_i = next((i for i, l in enumerate(raw) if str(l.get("id", "")).lower() in FLUIDIC_IDS),
                   None)
    if fluid_i is None:
        fluid_i = next((i for i, l in enumerate(raw)
                        if abs(float(l.get("thickness_mm", 0)) - depth_mm) < 1e-6), None)
    if fluid_i != 1:
        raise GeometryError(
            f"{chip.get('id')}: the fluidic layer must be the middle one of three "
            f"(found it at position {fluid_i})")
    layers, z = [], 0.0
    note = ""
    for role, l in zip(ROLES, raw):
        t = float(l.get("thickness_mm") or 0.0)
        if role == "fluidic" and abs(t - depth_mm) > 1e-6:
            note = (f"fluidic layer is {t:g} mm thick but the etch depth is {depth_mm:g} mm: "
                    f"modelled at the etch depth, the CFD's depth")
            t = depth_mm
        if t <= 0:
            raise GeometryError(f"{chip.get('id')}: layer {l.get('id')} has no thickness")
        layers.append(Layer(str(l.get("id") or role), role, str(l.get("material") or ""), z, z + t))
        z += t
    return Stack(layers, depth_mm, note)


@dataclass
class Feature:
    """One fluid feature in plan: a chamber, a folded lane, a channel run or a port pad."""

    id: str
    kind: str
    block: str
    stamps: list[Any]
    bounds: tuple[float, float, float, float]

    @property
    def span_min_mm(self) -> float:
        x0, y0, x1, y1 = self.bounds
        return min(x1 - x0, y1 - y0)

    @property
    def span_mm(self) -> float:
        """The unsupported width the lid has to bridge: a lane or channel's own width
        (its bounding box is the whole serpentine), a chamber's shorter side, a disc's
        diameter."""
        widths = []
        for st in self.stamps:
            if isinstance(st, foam_mesh.Seg):
                widths.append(st.w)
            elif isinstance(st, foam_mesh.Rect):
                widths.append(min(st.x1 - st.x0, st.y1 - st.y0))
            elif isinstance(st, foam_mesh.Disc):
                if self.kind in ("lane", "channel"):
                    continue                  # a joint disc at a bend, as wide as the lane
                widths.append(2 * st.r)
            elif isinstance(st, foam_mesh.Ring):
                widths.append(2 * st.r_outer)
        return max(widths) if widths else self.span_min_mm

    @property
    def span_max_mm(self) -> float:
        x0, y0, x1, y1 = self.bounds
        return max(x1 - x0, y1 - y0)


@dataclass
class Window:
    """The plan rectangle a model covers. A side that cuts through the chip is `cut`."""

    x0: float
    y0: float
    x1: float
    y1: float
    cut: dict[str, bool]
    target: str | None = None

    @property
    def size(self) -> tuple[float, float]:
        return (self.x1 - self.x0, self.y1 - self.y0)


@dataclass(frozen=True)
class PillarGrid:
    """Lid-support pillars inside one chamber: a regular grid, as sizers.py places them."""

    pitch_mm: float
    diameter_mm: float
    source: str = ""


class PlanGeometry:
    """The plan view of one chip as the FEA needs it."""

    def __init__(self, chip: dict):
        self.chip = chip
        self.chip_id = str(chip.get("id") or "chip")
        try:
            self.plan = foam_mesh.Plan(chip)
        except Exception as exc:  # the CFD's own refusal is the FEA's too
            raise GeometryError(f"{self.chip_id}: the plan view could not be built "
                                f"({type(exc).__name__}: {exc})") from exc
        self.depth_mm = float(self.plan.depth_mm)
        fp = chip.get("footprint") or {}
        try:
            self.footprint = (float(fp["x"]), float(fp["y"]))
        except (KeyError, TypeError, ValueError) as exc:
            raise GeometryError(f"{self.chip_id}: no footprint x/y in the spec") from exc
        self.unresolved: list[dict] = [dict(u) for u in self.plan.unresolved]
        self.unrepresented: list[dict] = [dict(u) for u in self.plan.unrepresented]
        self.features: list[Feature] = []
        for f in self.plan.features:
            self.features.append(Feature(f.id, f.kind, f.block, list(f.stamps),
                                         foam_mesh._stamp_bounds(f.stamps)))
        self.bores: dict[str, tuple[float, float, float]] = {}
        bore_default = float(contracts.floor("min_port_mm"))
        for pid, port in sorted(self.plan.ports.items()):
            pos = port.get("position") or [0, 0, 0]
            px, py = float(pos[0]), float(pos[1])
            bore = float(port["width_um"]) / 1000.0 if port.get("width_um") else bore_default
            self.bores[pid] = (px, py, bore / 2.0)
            pad = port.get("pad") or {}
            stamps: list[Any] = []
            if pad.get("size_mm"):
                h = float(pad["size_mm"]) / 2.0
                if str(pad.get("shape", "square")) in ("circle", "round", "disc"):
                    stamps = [foam_mesh.Disc(px, py, h)]
                else:
                    stamps = [foam_mesh.Rect(px - h, py - h, px + h, py + h)]
            else:
                # no pad: the bore opens onto whatever fluid is under it; the bore's own
                # footprint is not fluid in the etched layer
                stamps = []
            if stamps:
                self.features.append(Feature(pid, "port", "port_pad", stamps,
                                             foam_mesh._stamp_bounds(stamps)))
        if self.plan.crests:
            self.unrepresented.append({
                "feature_id": self.chip_id,
                "what": f"{len(self.plan.crests)} weir crest(s)",
                "why": "a crest stops short of the lid by its opening, so it never carries "
                       "the lid; it would only stiffen the base slightly",
                "effect": "modelled as fluid: the base is a little less stiff than built, "
                          "which is conservative for the floor and does not touch the lid",
            })
        self.index = {f.id: k for k, f in enumerate(self.features)}

    # -- queries -----------------------------------------------------------------------

    def feature(self, fid: str) -> Feature:
        try:
            return self.features[self.index[fid]]
        except KeyError as exc:
            raise GeometryError(f"{self.chip_id}: no feature {fid!r}") from exc

    def rasterise(self, xc: np.ndarray, yc: np.ndarray, pad: float,
                  pillars: dict[str, PillarGrid] | None = None) -> np.ndarray:
        """(nx, ny) feature index of the fluid in every plan cell; -1 is solid.

        Chambers first, then lanes, channels and pads, each claiming only cells nobody
        has claimed: a channel trimmed at a chamber wall never steals the chamber's cells.
        """
        out = -np.ones((xc.size, yc.size), dtype=np.int32)
        order = sorted(range(len(self.features)),
                       key=lambda k: ("chamber", "lane", "channel", "port").index(
                           self.features[k].kind) if self.features[k].kind in
                       ("chamber", "lane", "channel", "port") else 9)
        for k in order:
            m = foam_mesh._rasterise(self.features[k].stamps, xc, yc, pad)
            out[m & (out < 0)] = k
        for fid, grid in (pillars or {}).items():
            k = self.index.get(fid)
            if k is None:
                continue
            for (cx, cy) in pillar_centres(self.features[k], grid):
                disc = foam_mesh._rasterise([foam_mesh.Disc(cx, cy, grid.diameter_mm / 2)],
                                            xc, yc, pad)
                hit = disc & (out == k)
                if not hit.any():
                    raise GeometryError(
                        f"{self.chip_id}: a {grid.diameter_mm:g} mm pillar at ({cx:.3g}, "
                        f"{cy:.3g}) in {fid} falls between cell centres; the grid must be "
                        f"refined at the pillars (build_domain does this)")
                out[hit] = -1
        return out

    def bore_index(self, xc: np.ndarray, yc: np.ndarray, pad: float) -> np.ndarray:
        """(nx, ny) feature index of the port whose bore covers each cell; -1 elsewhere.

        A bore with no pad feature is indexed to whatever fluid lies under its centre.
        """
        out = -np.ones((xc.size, yc.size), dtype=np.int32)
        under = self.rasterise(xc, yc, pad)
        for pid, (px, py, r) in self.bores.items():
            m = foam_mesh._rasterise([foam_mesh.Disc(px, py, r)], xc, yc, pad)
            if not m.any():
                continue
            k = self.index.get(pid)
            if k is None:
                vals = under[m]
                vals = vals[vals >= 0]
                k = int(np.bincount(vals).argmax()) if vals.size else -1
            out[m] = k
        return out

    def window(self, target: str | None = None, margin_mm: float = 0.0) -> Window:
        """The whole chip, or a target feature's bounding box grown by `margin_mm`."""
        fx, fy = self.footprint
        if target is None:
            return Window(0.0, 0.0, fx, fy, {s: False for s in ("xmin", "xmax", "ymin", "ymax")})
        x0, y0, x1, y1 = self.feature(target).bounds
        w = Window(max(0.0, x0 - margin_mm), max(0.0, y0 - margin_mm),
                   min(fx, x1 + margin_mm), min(fy, y1 + margin_mm), {}, target)
        w.cut = {"xmin": w.x0 > 1e-9, "xmax": w.x1 < fx - 1e-9,
                 "ymin": w.y0 > 1e-9, "ymax": w.y1 < fy - 1e-9}
        return w


def pillar_centres(feature: Feature, grid: PillarGrid) -> list[tuple[float, float]]:
    """Pillar centres in a box chamber: the count sizers.pillars_for_span places, evenly.

    sizers.py: nx = floor(x / pitch) - 1 when x > pitch, at least one; same in y.
    """
    x0, y0, x1, y1 = feature.bounds
    sx, sy = x1 - x0, y1 - y0
    p = grid.pitch_mm
    nx = max(1, int(math.floor(sx / p)) - 1) if sx > p else 0
    ny = max(1, int(math.floor(sy / p)) - 1) if sy > p else 0
    xs = [x0 + (i + 1) * sx / (nx + 1) for i in range(nx)]
    ys = [y0 + (j + 1) * sy / (ny + 1) for j in range(ny)]
    return [(x, y) for x in xs for y in ys]


@dataclass
class GridSettings:
    """Mesh density. Fine near the target feature's edges and the bonded interfaces."""

    h_coarse_mm: float = 0.2
    h_fine_mm: float = 0.025
    band_mm: float = 0.1
    hz_fine_mm: float = 0.04
    growth: float = 1.5
    min_cells: dict[str, int] = field(default_factory=lambda: {"base": 3, "fluidic": 4,
                                                               "lid": 5})

    def scaled(self, factor: float) -> "GridSettings":
        """Every size divided by `factor`, for convergence studies."""
        return GridSettings(self.h_coarse_mm / factor, self.h_fine_mm / factor,
                            self.band_mm, self.hz_fine_mm / factor, self.growth,
                            {k: int(math.ceil(v * factor)) for k, v in self.min_cells.items()})


def z_lines(stack: Stack, g: GridSettings) -> np.ndarray:
    """Graded z lines: fine at both bonded interfaces, coarser through the sheets."""
    interfaces = [stack.fluidic.z0, stack.fluidic.z1]
    out: list[float] = []
    for layer in stack.layers:
        n = g.min_cells.get(layer.role, 3)
        h_coarse = layer.thickness_mm / n
        lines = axis_lines(layer.z0, layer.z1, h_coarse, min(g.hz_fine_mm, h_coarse),
                           refine_at=[z for z in interfaces if layer.z0 - 1e-9 <= z <= layer.z1 + 1e-9],
                           band=2 * g.hz_fine_mm, growth=g.growth)
        if lines.size - 1 < n:
            lines = np.linspace(layer.z0, layer.z1, n + 1)
        out.extend(lines.tolist())
    return np.unique(np.round(np.array(out), 12))


def build_domain(geom: PlanGeometry, stack: Stack, window: Window,
                 materials: dict[str, Elastic], grid: GridSettings | None = None, *,
                 pillars: dict[str, PillarGrid] | None = None,
                 refine: Iterable[str] = ()) -> VoxelDomain:
    """One window of one chip as a voxel domain, ready for `solid.solve`.

    `materials` maps a layer ROLE (base, fluidic, lid) to its elastic properties.
    `refine` names features whose edges get the fine grid (default: the window's target).
    Supports: the base rests on a rigid flat stage (u_z = 0 on the underside); a side
    that cuts through the chip is a symmetry plane (no normal displacement); a side on the
    chip's own edge is free. With no cut side at all, two pins remove the in-plane rigid
    body motion.
    """
    g = grid or GridSettings()
    targets = set(refine) | ({window.target} if window.target else set())
    edges_x: list[float] = []
    edges_y: list[float] = []
    for fid in targets:
        x0, y0, x1, y1 = geom.feature(fid).bounds
        edges_x += [x0, x1]
        edges_y += [y0, y1]
    # every pillar gets fine cells: a pillar narrower than a coarse cell would otherwise
    # fall between cell centres and silently vanish
    for fid, pg in (pillars or {}).items():
        if fid in geom.index:
            for (cx, cy) in pillar_centres(geom.feature(fid), pg):
                edges_x += [cx - pg.diameter_mm / 2, cx + pg.diameter_mm / 2]
                edges_y += [cy - pg.diameter_mm / 2, cy + pg.diameter_mm / 2]
    # Channels narrower than two coarse cells are rasterised at the coarse size away from
    # the refined target: a 0.2 mm channel may come out one cell wide. That changes how
    # much solid surrounds it, not the target's lid, so it is reported, not refined.
    h_coarse = g.h_coarse_mm
    h_fine = min(g.h_fine_mm, h_coarse)
    coarse_features = sorted(f.id for f in geom.features
                             if f.kind in ("channel", "lane") and f.id not in targets
                             and _overlaps(f.bounds, window) and f.span_min_mm < 2 * h_coarse)
    x = axis_lines(window.x0, window.x1, h_coarse, h_fine, edges_x, g.band_mm, g.growth)
    y = axis_lines(window.y0, window.y1, h_coarse, h_fine, edges_y, g.band_mm, g.growth)
    z = z_lines(stack, g)
    xc, yc, zc = (x[1:] + x[:-1]) / 2, (y[1:] + y[:-1]) / 2, (z[1:] + z[:-1]) / 2
    pad = float(max(np.diff(x).max(), np.diff(y).max()))

    fluid = geom.rasterise(xc, yc, pad, pillars)
    bores = geom.bore_index(xc, yc, pad)
    role_of = np.empty(zc.size, dtype=object)
    for k, zz in enumerate(zc):
        role_of[k] = next(l.role for l in stack.layers if l.z0 <= zz <= l.z1)
    in_fluidic = np.array([r == "fluidic" for r in role_of])
    in_lid = np.array([r == "lid" for r in role_of])

    nx, ny, nz = xc.size, yc.size, zc.size
    solid = np.ones((nx, ny, nz), dtype=bool)
    group = -np.ones((nx, ny, nz), dtype=np.int32)
    cav = fluid >= 0
    solid[:, :, in_fluidic] &= ~cav[:, :, None]
    group[:, :, in_fluidic] = np.where(cav[:, :, None], fluid[:, :, None], -1)
    hole = bores >= 0
    solid[:, :, in_lid] &= ~hole[:, :, None]
    group[:, :, in_lid] = np.where(hole[:, :, None], bores[:, :, None], group[:, :, in_lid])

    props: list[Elastic] = []
    material = np.zeros((nx, ny, nz), dtype=np.int32)
    for mi, role in enumerate(ROLES):
        if role not in materials:
            raise GeometryError(f"no elastic properties for the {role} layer")
        props.append(materials[role])
        material[:, :, np.array([r == role for r in role_of])] = mi

    supports: dict[str, tuple[int, ...]] = {"zmin": (2,)}
    pins: list[tuple[tuple[float, float, float], tuple[int, ...]]] = []
    if window.cut.get("xmin"):
        supports["xmin"] = (0,)
    if window.cut.get("xmax"):
        supports["xmax"] = (0,)
    if window.cut.get("ymin"):
        supports["ymin"] = (1,)
    if window.cut.get("ymax"):
        supports["ymax"] = (1,)
    has_x = "xmin" in supports or "xmax" in supports
    has_y = "ymin" in supports or "ymax" in supports
    if not has_x:
        pins.append(((window.x0, window.y0, 0.0), (0,)))
    if not has_y:
        pins.append(((window.x0, window.y0, 0.0), (1,)))
    if not has_x and not has_y:
        pins.append(((window.x1, window.y0, 0.0), (1,)))

    k_floor = int(np.argmin(np.abs(z - stack.fluidic.z0)))
    k_ceiling = int(np.argmin(np.abs(z - stack.fluidic.z1)))
    meta = {
        "chip_id": geom.chip_id, "window": [window.x0, window.y0, window.x1, window.y1],
        "cut": dict(window.cut), "target": window.target,
        "k_floor": k_floor, "k_ceiling": k_ceiling, "fluid_plan": fluid, "bore_plan": bores,
        "h_coarse_mm": h_coarse, "h_fine_mm": h_fine, "hz_fine_mm": g.hz_fine_mm,
        "under_resolved": coarse_features,
        "pillars": {fid: {"pitch_mm": p.pitch_mm, "diameter_mm": p.diameter_mm,
                          "count": len(pillar_centres(geom.feature(fid), p)),
                          "source": p.source}
                    for fid, p in (pillars or {}).items() if fid in geom.index},
    }
    return VoxelDomain(x, y, z, solid, material, props, group,
                       [f.id for f in geom.features], supports=supports, pins=pins,
                       interfaces={"base": k_floor, "lid": k_ceiling}, meta=meta)


def _overlaps(bounds: tuple[float, float, float, float], window: Window) -> bool:
    x0, y0, x1, y1 = bounds
    return not (x1 < window.x0 or x0 > window.x1 or y1 < window.y0 or y0 > window.y1)
