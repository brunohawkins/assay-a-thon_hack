# FEA summary: does each chip hold together?

Solver validation: all 8 checks pass (2026-11-18); see `docs/fea/validation.md`.

Burst = lid-bond burst pressure by the coupled stress-and-energy criterion (assay2chip/fea/bond.py), lower end of its bracket. **Weak bond** uses a fracture energy of 1 J/m2, which reproduces the only published thermal-fusion burst series; **literature** uses the contract's pull-off strength and crack-opening energy. Sag = elastic lid sag into the cavity under the bonding press with a compliant pad, as a share of the cavity depth (a LOWER bound near Tg, where the polymer creeps).

| chip | target | span mm | lid mm | depth um | protocol peak | burst, weak bond | burst, literature | bonding sag (pad) | rigid platen sag | depth change at 20 kPa | worst finding |
|---|---|---|---|---|---|---|---|---|---|---|---|
| module1_v1 | a_cx | 2.5 | 3 | 300 | 9.17 Pa | 1.43 MPa | 2.32 MPa | 5.42% | 14.52 um | 0.0094% | low |
| module1_v1 | n_cx | 2.5 | 3 | 300 | 9.17 Pa | 1.37 MPa | 6.51 MPa | 5.38% | 14.4 um | 0.0094% | low |
| module3_v1_translated | main_trap | 11.3 | 1 | 300 | 249 Pa | 105 kPa | 350 kPa | reaches the floor (1.28x depth, elastic) | 3.34 um | 0.82% | blocker |
| module3_v1_translated | capsule_prefilter | 0.8 | 1 | 300 | 249 Pa | 3.02 MPa | 10.1 MPa | 0.494% | 1.96 um | 0.0024% | none |
| module4_v1 | sub_3 | 3.6 | 1 | 300 | 51 Pa | 444 kPa | 963 kPa | 5.32% | 2.83 um | 0.041% | low |
| module4_v1 | node_3 | 0.6 | 1 | 300 | 51 Pa | 3.19 MPa | 11.8 MPa | 0.494% | 1.54 um | 0.0034% | none |
| module5_v1 | react_cx | 3 | 1 | 300 | 16.2 Pa | 477 kPa | 1.53 MPa | 4.76% | 2.09 um | 0.029% | none |
| module5_v1 | bead_cx | 2.5 | 1 | 300 | 8.68 Pa | 504 kPa | 1.62 MPa | 3.21% | 2.03 um | 0.02% | none |
| module1_target_v1 | g_f1 | 14 | 3 | 300 | - | 228 kPa | 795 kPa | 26.3% (pillars: 5mm pitch 21.8%, 10mm pitch 22.1%) | 8.41 um | 0.17% | high |
| module1_target_v1 | a_f1 | 11 | 3 | 300 | - | 307 kPa | 1.09 MPa | 16.1% (pillars: 5mm pitch 13.8%, 10mm pitch 13.8%) | 7.76 um | 0.1% | medium |
| cell_prep_v1 | cult_1 | 4.87 | 0.2 | 150 | 20.7 Pa | 44 kPa | 142 kPa | reaches the floor (11.1x depth, elastic) | 1.96 um | 7% | blocker |
| cell_prep_v1 | qc_1 | 1.95 | 0.2 | 150 | 3.12 Pa | 256 kPa | 841 kPa | 40% | 1.47 um | 0.25% | high |
| spc_demo_v1 | aq_merge | 0.3 | 0.2 | 150 | 6.47 Pa | 4.93 MPa | 16.9 MPa | 0.662% | 0.64 um | 0.0035% | none |
| spc_demo_v1 | xj_1 | 0.3 | 0.2 | 150 | 6.47 Pa | 315 kPa | 315 kPa | 1.4% | 0.92 um | 0.008% | none |
| sctip_spc_v1 | trap_1 | 2.69 | 0.2 | 150 | 2.64 Pa | 170 kPa | 562 kPa | 82.3% | 1.57 um | 0.58% | high |
| sctip_spc_v1 | brk_1 | 1.54 | 0.2 | 150 | 3.07 Pa | 296 kPa | 954 kPa | 21% | 1.37 um | 0.15% | medium |
| ipsc_to_mgl_chip_v1 | m1_expand | 3.84 | 3 | 300 | 14.9 Pa | 251 kPa | 251 kPa | 7.1% | 17.44 um | 0.013% | low |
| ipsc_to_mgl_chip_v1 | mat_4 | 3.07 | 3 | 300 | 14.9 Pa | 276 kPa | 276 kPa | 5.6% | 15.35 um | 0.0098% | low |
| demo_small_c1 | wash_2 | 2.11 | 1 | 300 | 430 Pa | - | - | - | - | 0.012% | medium |
| demo_small_c1 | pool_1 | 1.49 | 1 | 300 | 252 Pa | - | - | - | - | 0.0069% | medium |

