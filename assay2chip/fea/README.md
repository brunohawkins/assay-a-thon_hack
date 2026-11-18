# assay2chip/fea: does the chip itself hold together?

The CFD (`assay2chip/cfd`, `assay2chip/foam`) treats every wall as rigid and every bond
as perfect. This package checks both assumptions with a 3D linear-elastic finite-element
model of the chip body, and answers the structural questions a chip has to pass before
it is worth printing:

| check | question | judged against |
|---|---|---|
| `bond` | at what pressure does the lid bond burst? | the protocol's own peak pressure (from the CFD) and the contract's 20 kPa demo drive ceiling |
| `bonding_sag` | does the bonding press push the lid into the chamber? | the chamber depth (5/10/25/100% ladder) |
| `rigid_wall` | is the CFD's rigid-wall assumption true? | 1% depth change (3% hydraulic resistance) at the protocol's peak |
| `stress` | is the body overstressed, or past crazing stress if a solvent runs through it? | the material's design stress and craze stress |
| `weir_gap` | does the lid lift off a weir crest far enough to let the cargo through? | the CFD's retention limit (`trap.gap_factor_high` x the smallest capsule) |
| `bonding_sag_pillars_*` | does the contract's lid-support pillar rule actually hold a `pillar_array` lid up? | the same depth ladder, with the pillars `parts/sizers.py` would place |

    pip install -r requirements-fea.txt                    # scikit-fem, pyamg (an extra)
    python -m assay2chip.fea.validate                     # check the solver first (~20 min)
    python -m assay2chip.fea.run --chip chip/module4_v1.json
    python -m assay2chip.fea.run --key --summary docs/fea  # the key chips, hours (one at a time)
    python -m assay2chip.fea.run --key --rereport --summary docs/fea   # reports only
    python -m unittest tests.test_fea -v                   # fast tests, seconds

Results go to `assay2chip/work/<chip_id>/fea/` (`fea.json`, `findings.json` in the CFD's
`Finding` shape, `report.md`, `figures/`). `docs/fea/summary.md` is the cross-chip table
and `docs/fea/validation.md` the solver checks; `docs/fea/README.md` says what the runs found.

## The model

* **Geometry** comes from `assay2chip.foam.mesh.Plan`, which defers to `assay2chip.cfd.mesh`:
  no fourth geometry implementation. The FEA adds the layer stack (`layers`, bottom up:
  base, fluidic, lid), port bores through the lid, port pads, and, on request, the lid
  pillars `sizers.py` would place. Weir crests are modelled as fluid (a crest never touches
  the lid).
* **Mesh**: a tensor grid of hexahedra with the cavities removed, fine at the target's
  edges and at the bonded interfaces. Each target chamber is solved in a window of the chip
  around it; a window side that cuts the chip is a symmetry plane, the base sits on a rigid
  stage.
* **Solver** (`solid.py`): trilinear bricks, assembled from closed-form brick matrices
  (checked against scikit-fem's own assembly to 1e-14), solved by sparse LU or
  AMG-preconditioned CG. Small strain, linear elastic, isotropic. Debonds are real cracks:
  interface nodes are split and the crack faces carry the cavity pressure.
* **Materials** (`materials.py`) come only from `contracts/materials.json`: the nested
  `mechanical` and `bonding` blocks, every number with its source and a status
  (VERIFIED / UNVERIFIED / ASSUMPTION). Modulus is interpolated against temperature and
  never extrapolated. A material or property the contract lacks is reported as unchecked.
* **Loads** (`loads.py`): operating pressures are the reduced CFD's own answer, the
  envelope over every protocol step, put on every cavity in the window at once. The
  hottest protocol step sets the modulus. The bonding press is the contract's recipe at
  the bonding temperature.

## The bond criterion

A bond strength is a stress, and a channel pressure is a pressure. Lid bending
concentrates load at the cavity edge, where the interface meets a re-entrant corner and
the elastic stress is singular. "Peak stress > strength" is therefore mesh-dependent.
"Energy release > fracture energy" needs an assumed flaw size, because a corner is not a
crack. `bond.py` uses the **coupled stress-and-energy criterion** (Leguillon 2002,
doi:10.1016/S0997-7538(01)01184-6): a debond of length `da` forms when the intact peel
stress exceeds the pull-off strength all along `da` **and** the energy released by
opening `da` exceeds the fracture energy. The lowest pressure at which some `da` meets
both conditions is the burst. It needs exactly the two numbers the contract holds, and
`validate.py` shows it is mesh-converged (2%).

**The literature bond is not conservative.** Against the only published thermal-fusion
burst series found (Dathathreya 2016: PMMA, 250 um lid, 10 um deep channels, 551 to
912 kPa), the contract's PMMA values (153 kPa pull-off, 19 J/m2) overpredict the burst
4 to 10 times. A fracture energy of 1 J/m2 reproduces the two wide channels within 24%.
That is the **weak bond** (`bond.WEAK_BOND_GC_J_M2`), and verdicts use it. The literature
value is reported alongside. Those test bonds were pressed at only 2 to 15 kPa, and
Uba 2015 measured 1.4 J/m2 for a COC bond that failed on filling, so 1 J/m2 is a
plausible floor for a poorly pressed bond.

## What it does not do

* **No creep or viscoplasticity.** The chip is bonded within a few degrees of Tg, where
  the polymer flows. Elastic bonding sag is therefore a LOWER bound: a "pass" means the
  elastic lid does not sag, not that the bond will not collapse the chamber. A sag that
  already reaches the floor elastically is a definite failure.
* **No contact.** Past the floor, the linear model is not valid; the finding says so.
* **No thermal or residual stress** from bonding or from a 98 C step; no fatigue from cycling.
* **Uncalibrated bond.** No paper reports both a pull-off strength and a burst pressure for
  one thermally fused geometry, and there is no bond data at all for the COP grades. A
  burst test of a coupon from our own press would replace both bond inputs.
* **Pump stall pressure is unknown.** A blocked outlet takes the line to the pump's stall
  pressure, which is the real worst case; it is judged here only by comparing the burst
  with the 20 kPa demo ceiling.
* **Chambers only.** Targets are the widest distinct chambers. Channels (0.2 to 0.3 mm)
  are inside each target's window but are not themselves targets.
* **Windowed.** Each target is solved in a window with symmetry cuts; far-away features do
  not load it.
