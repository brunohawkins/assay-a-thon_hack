"""Checks assay2chip/fea: the solver, the bond criterion, the geometry and the contracts.

    python -m unittest tests.test_fea -v

Fast (well under a minute): small domains only. The slow checks against published data
and beam theory live in `python -m assay2chip.fea.validate`, which writes
docs/fea/validation.md.
"""

from __future__ import annotations

import json
import sys
import unittest
from dataclasses import replace
from pathlib import Path

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

try:  # the FEA is an extra (requirements-fea.txt), like the OpenFOAM layer
    import skfem  # noqa: F401
    HAS_SKFEM = True
except ImportError:
    HAS_SKFEM = False
NEEDS = "assay2chip/fea needs requirements-fea.txt (scikit-fem, pyamg)"

if HAS_SKFEM:
    from assay2chip.fea import bond as B
    from assay2chip.fea import materials as M
    from assay2chip.fea.analyse import pick_targets
    from assay2chip.fea.geometry import PlanGeometry, stack_of
    from assay2chip.fea.solid import (Elastic, Loads, SolidError, VoxelDomain, axis_lines,
                                      solve)
    from assay2chip.fea.validate import channel_strip

    MAT = Elastic("test", 3000.0, 0.35)


def block(top_pa=0.0, top_uz=None):
    x, y, z = np.linspace(0, 2, 5), np.linspace(0, 1, 3), np.array([0, 0.1, 0.35, 1.0])
    sh = (4, 2, 3)
    d = VoxelDomain(x, y, z, np.ones(sh, bool), np.zeros(sh, int), [MAT], -np.ones(sh, int), [],
                    supports={"zmin": (2,), "xmin": (0,), "ymin": (1,)})
    return solve(d, Loads(group_pa=np.zeros(0), top_pa=top_pa, top_uz_mm=top_uz))


@unittest.skipUnless(HAS_SKFEM, NEEDS)
class TestSolid(unittest.TestCase):
    def test_uniform_compression_is_exact(self):
        s = block(top_pa=1000.0)
        np.testing.assert_allclose(s.stress[2], -1e-3, rtol=1e-9)
        self.assertLess(np.abs(s.stress[[0, 1, 3, 4, 5]]).max(), 1e-12)

    def test_rigid_platen_force_matches_uniaxial_stress(self):
        s = block(top_uz=1e-4)                      # sides free: uniaxial stress E * strain
        self.assertAlmostEqual(s.platen_force_n / s.platen_area_mm2, 3000.0 * 1e-4, places=9)

    def test_platen_cannot_be_both_pressure_and_displacement(self):
        with self.assertRaises(SolidError):
            block(top_pa=1.0, top_uz=1e-4)

    def test_brick_assembly_matches_skfem(self):
        d = channel_strip(0.6, 0.1, 0.3, 0.3, 0.4, MAT, 0.05, 0.05)
        loads = Loads(group_pa=np.array([1000.0]))
        a, b = solve(d, loads, fast=False), solve(d, loads, fast=True)
        self.assertLess(np.abs(a.u - b.u).max() / np.abs(a.u).max(), 1e-8)

    def test_sealed_cavity_is_in_equilibrium(self):
        s = solve(channel_strip(1.0, 0.3, 1.0, 0.5, 1.0, MAT, 0.05, 0.04),
                  Loads(group_pa=np.array([1000.0])))
        self.assertLess(s.equilibrium_error, 1e-8)

    def test_pressure_opens_the_cavity(self):
        d = channel_strip(1.0, 0.1, 0.25, 0.5, 0.5, MAT, 0.05, 0.04)
        s = solve(d, Loads(group_pa=np.array([1000.0])))
        gap = s.gap_change_mm(d.interfaces["base"], d.interfaces["lid"])
        self.assertGreater(np.nanmax(gap), 0.0)

    def test_debonding_releases_energy(self):
        d = channel_strip(1.0, 0.01, 0.25, 1.0, 1.0, MAT, 0.025, 0.02)
        loads = Loads(group_pa=np.array([1000.0]))
        s1 = solve(d, loads)
        rows = B.edge_rows(d, "lid", 0, "all", max_mm=0.3)
        cracked = replace(d, cracks={"lid": rows.row_of >= 0}, crack_groups={"lid": 0})
        s2 = solve(cracked, loads)
        self.assertGreater(s2.mesh.p.shape[1], s1.mesh.p.shape[1])   # nodes were split
        self.assertGreater(s2.work_nmm, s1.work_nmm)                 # and it got softer

    def test_axis_lines_keep_every_feature_edge(self):
        lines = axis_lines(0.0, 5.0, 0.5, 0.05, refine_at=[1.234, 3.3], band=0.1)
        for edge in (0.0, 1.234, 3.3, 5.0):
            self.assertTrue(np.isclose(lines, edge).any(), edge)
        self.assertLessEqual(np.diff(lines).max(), 0.5 + 1e-9)


@unittest.skipUnless(HAS_SKFEM, NEEDS)
class TestBond(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.dom = channel_strip(1.0, 0.01, 0.25, 1.0, 1.0, Elastic("pmma", 3300.0, 0.37),
                                0.025, 0.02)
        cls.loads = Loads(group_pa=np.array([1000.0]))
        cls.ref = solve(cls.dom, cls.loads)

    def crit(self, gc, cache=None):
        return B.coupled_criterion(self.dom, self.loads, "lid", 0, 153.0, gc, side="all",
                                   reference=self.ref, max_debond_mm=0.95, cache=cache)

    def test_burst_is_bracketed_and_positive(self):
        r = self.crit(19.0)
        self.assertTrue(r.bracketed, r.notes)
        self.assertGreater(r.burst_low_pa, 0)
        self.assertLessEqual(r.burst_low_pa, r.burst_pa)

    def test_a_weaker_bond_bursts_lower(self):
        self.assertLess(self.crit(1.0).burst_pa, self.crit(19.0).burst_pa)

    def test_the_debond_solves_are_shared(self):
        cache: dict = {}
        first = self.crit(19.0, cache)
        n = len(cache)
        again = self.crit(19.0, cache)
        self.assertEqual(len(cache), n)
        self.assertEqual(first.burst_pa, again.burst_pa)

    def test_burst_is_independent_of_the_reference_pressure(self):
        loads = Loads(group_pa=np.array([7.0]))
        r = B.coupled_criterion(self.dom, loads, "lid", 0, 153.0, 19.0, side="all",
                                max_debond_mm=0.95)
        self.assertAlmostEqual(r.burst_pa / self.crit(19.0).burst_pa, 1.0, places=6)


@unittest.skipUnless(HAS_SKFEM, NEEDS)
class TestGeometryAndContracts(unittest.TestCase):
    def test_module4_stack_and_targets(self):
        chip = json.loads((ROOT / "chip" / "module4_v1.json").read_text())
        geom = PlanGeometry(chip)
        stack = stack_of(chip, geom.depth_mm)
        self.assertEqual([l.role for l in stack.layers], ["base", "fluidic", "lid"])
        self.assertAlmostEqual(stack.lid.thickness_mm, 1.0)
        targets = pick_targets(geom, 2)
        # four identical substrate chambers are ONE target
        self.assertEqual(sum(t.startswith("sub_") for t in targets), 1)

    def test_a_lane_is_as_wide_as_its_lane_not_its_serpentine(self):
        chip = json.loads((ROOT / "chip" / "cell_prep_v1.json").read_text())
        geom = PlanGeometry(chip)
        lane = next(f for f in geom.features if f.kind == "lane")
        self.assertLess(lane.span_mm, 0.5)
        self.assertGreater(lane.span_max_mm, 2.0)

    def test_every_number_the_fea_uses_carries_a_status(self):
        for name in ("pmma", "coc", "cop_1060r", "cop_1420r"):
            m = M.mechanical(name)
            for q in (m.youngs_modulus, m.poisson_ratio):
                self.assertIn(q.status, ("VERIFIED", "UNVERIFIED", "ASSUMPTION"), name)
        b = M.bonding("coc")
        self.assertEqual(b.pull_off_strength.status, "VERIFIED")
        self.assertEqual(b.fracture_energy.status, "ASSUMPTION")    # a proxy grade
        self.assertFalse(M.bonding("cop_1060r").any_strength)        # honestly absent

    def test_modulus_is_never_extrapolated(self):
        pmma = M.mechanical("pmma")
        self.assertLess(pmma.modulus_at(95)[0], pmma.modulus_at(23)[0])
        with self.assertRaises(M.MaterialError):
            pmma.modulus_at(98)

    def test_the_cfd_still_reads_no_top_level_bond_strength(self):
        """The bond data is nested so the CFD's leak check (pressure vs stress) is unchanged."""
        from assay2chip.cfd import analyse
        value, _material, _note = analyse.bond_strength_kpa({"layers": [{"material": "coc"}]})
        self.assertIsNone(value)


if __name__ == "__main__":
    unittest.main()
