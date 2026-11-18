# FEA solver validation

Run 2026-11-18 by `python -m assay2chip.fea.validate`: all checks pass (1086 s).

| check | result | what it shows |
|---|---|---|
| patch | pass | uniform 1 kPa compression: sigma_zz error 1.7e-15, other components 1.0e-15 (relative) |
| fast_assembly | pass | brick assembly vs skfem assembly, two materials and a cavity: max displacement difference 1.3e-14 (relative) |
| equilibrium | pass | applied load vs support reaction: 6.2e-15 |
| lid_vs_timoshenko | pass | clamped lid strip: Hex2 = 0.984 of Timoshenko at L/t 10; Hex1 at the chip's 8 cells through a lid = 0.981-0.986 of Hex2 at L/t 3.6-10 (slightly stiff: lid deflections are UNDER-predicted by up to 1.9%); Hex2/Timoshenko on the deep strips 0.973 at L/t 5.0, 0.964 at L/t 3.6 (beam theory's own error) |
| energy_vs_beam | pass | energy release rate of a long debond / clamped-beam theory: 1.240 at a/h=7, 1.031 at a/h=13, 0.951 at a/h=21 (within the 2h/a root-compliance bound at every length) |
| bond_mesh | pass | coupled bond criterion on a 0.25 mm lid strip, cells 12.5 vs 6.25 um at the edge: burst moves at most 2.2% |
| dathathreya_burst | pass | published PMMA thermal-fusion bursts (Dathathreya 2016: 250 um lid, 10 um deep channels 1.0/0.5/0.1 mm wide, 551/800/912 kPa). Literature bond (153 kPa, 19 J/m2) predicts 2134/4082/8939 kPa, 3.9-9.8x too high, so it is NOT conservative. Weak bond (1 J/m2) predicts 514/992/2806 kPa: within 24% on the two wide channels, 3.1x high on the 0.1 mm one (likely failing elsewhere, e.g. at the inlet; the thesis does not say). Best-fit fracture energy for the wide channels: 0.97 J/m2. Bonded wall width is not published; modelled as 1 mm. |
| chip_mesh | pass | module4_v1 sub_1, edge cells 50 vs 25 um: depth_change_nm_per_kpa 0.3%, burst_weak_kpa 0.3%, burst_lit_kpa 2.2%, sag_pad_um 0.3% |
