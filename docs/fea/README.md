# What the structural FEA found

`assay2chip/fea` (see its README) was run on ten chips: every chip printed for the demo or
that a module design is built on, plus the thin-lid and pillar-array chips. The full table
is `summary.md`; the solver checks are `validation.md` (all eight pass). Three figures are
in `figures/`. Per-chip reports
and figures are regenerated into `assay2chip/work/<chip_id>/fea/` by
`python -m assay2chip.fea.run --key --summary docs/fea`.

## 1. The CFD's rigid-wall assumption holds

At the protocols' own peak pressures (all under 0.5 kPa), no chamber's depth changes by
more than about 0.01%, so the CFD's resistances (depth^-3) are good to about 0.03%. Even at the
contract's 20 kPa demo drive ceiling the change is under 1% everywhere except
`cell_prep_v1`'s culture chamber (7%, a 0.2 mm lid over a 4.9 mm span).

## 2. The bonds hold the protocols' pressures by a wide margin

Lid-bond burst pressure, by the coupled stress-and-energy criterion with the WEAK bond
(1 J/m2, calibrated on the only published thermal-fusion burst series): at least 105 kPa
on every chip with bond data except `cell_prep_v1` (44 kPa). On every chip where the CFD
ran, that is at least 400 times the chip's own protocol peak. Against the 20 kPa demo ceiling the thinnest margin is
`cell_prep_v1`'s culture chamber, 2.2 times; then `module3_v1_translated`'s 11.3 mm main
trap, 5 times. With the literature bond values the bursts are 2 to 5 times higher, but
those values overpredict the published bursts 4 to 10 times, so they are not used for
verdicts.

The contract's `demo.max_drive_pressure_kpa` (20 kPa) was a placeholder "for how much
pressure the bonded seal will take". On every chip with bond data it is below the
weak-bond burst, so it is safe to keep, by a factor of 2.2 on the worst chamber.

## 3. Bonding, not operation, is the structural risk

Elastic lid sag into the chamber under the bonding press, with a compliant pad (the worst
case), at the contract's bonding recipe:

| chip | chamber | lid | span | sag | verdict |
|---|---|---|---|---|---|
| cell_prep_v1 | cult_1 | 0.2 mm | 4.9 mm | lid reaches the floor (elastic 11x the 150 um depth) | blocker |
| module3_v1_translated | main_trap | 1 mm | 11.3 mm | lid reaches the floor (128% of 300 um) | blocker |
| sctip_spc_v1 | trap_1 | 0.2 mm | 2.7 mm | 82% | high |
| cell_prep_v1 | qc_1 | 0.2 mm | 1.9 mm | 40% | high |
| module1_target_v1 | g_f1 | 3 mm | 14 mm | 26% (22% with the pillars below) | high |

Under a rigid platen (no pad) the same lids sag at most 18 um everywhere. The press
fixture therefore decides whether these chips survive bonding. The model is elastic, and
bonding runs within 4 C (COC) or 10 C (PMMA) of Tg, where the polymer creeps, so these
sags are LOWER bounds. A "pass" here does not rule out creep collapse over a long hold.

Fixes, in order of cost: bond with a rigid platen and no compliant pad; add lid-support
pillars; use a thicker lid.

**The lid-support pillars barely help under a compliant pad.** `module1_target_v1`'s
pillar-array fields (14 x 15.75 mm and 11 x 14 mm under a 3 mm lid) were solved again with
the pillars `parts/sizers.py` places under the contract's 5-10 mm pitch rule (0.4 mm
diameter, floor(span / pitch) - 1 per axis). Two pillars at 5 mm pitch cut `g_f1`'s sag
from 26% to 22% of the depth; one pillar at 10 mm, to 22%; `a_f1`'s single pillar, from 16%
to 14%. A rough tributary-area estimate (not an FEA output) shows why: a 0.4 mm pillar
carrying its share of a 2.3 MPa press over a bay of about 5 x 7 mm would be loaded to
hundreds of MPa, far past COC's strength, so a pillar that slim compresses instead of
holding the lid up. Under a rigid platen the pillars are not needed (8 um sag without
them). Under a pad they would need to be far thicker or denser than the rule places them.

## 4. The weirs keep their gap

The lid lifts at most about 0.18 um off any weir crest at the 20 kPa demo drive (nanometres at
the protocols' pressures). The CFD's retention headroom on these weirs is 1.8 um, so lid
deflection does not erode it. As the CFD found, fabrication tolerance in z is what
decides whether a weir retains its cargo.

## 5. Stress is far below the material limits

Worst element-average von Mises stress at the 20 kPa drive: 0.25 of the COC design stress
(`cell_prep_v1`), under 0.1 elsewhere.

## 6. What is unchecked

* `demo_small_c1` (COP 1060R): no bond strength, fracture energy or bonding recipe has
  been found for any COP grade, so its bond and bonding sag are unchecked.
* `module1_target_v1`: the reduced CFD did not finish within its 15-minute budget on the
  full plate (242 steps, 63 chambers), so the chip was judged on the 20 kPa demo
  ceiling. Its protocol runs an organic quench and a volatile rinse, and the contract has
  no crazing stress for COC.
* The `e2e_*` chips name `cop_zeonor_1060r`, which is not an id or alias in
  `contracts/materials.json`. The FEA refuses them rather than guess.
* No bond input is calibrated on our own process. One burst test of a bonded coupon from
  our press, with its lid thickness, channel width and bonded wall width recorded, would
  replace the weak-bond assumption.
