"""assay2chip.fea: does the chip itself hold together? Linear-elastic FEA of the chip body.

The CFD in assay2chip/cfd and assay2chip/foam treats every wall as rigid and every bond as
perfect. This package checks both assumptions, with the same discipline: numbers come from
contracts, every assumption is flagged, and a solver nobody has validated is not trusted.

    python -m assay2chip.fea.run --chip chip/module4_v1.json
    python -m assay2chip.fea.run --all
    python -m assay2chip.fea.validate

See assay2chip/fea/README.md.
"""
