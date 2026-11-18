"""Run the structural checks on chips and write what they found.

    python -m assay2chip.fea.run --chip chip/module4_v1.json
    python -m assay2chip.fea.run --chip chip/module1_target_v1.json --targets g_f1
    python -m assay2chip.fea.run --key --summary docs/fea      # the chips that were built on

Per chip, into assay2chip/work/<chip_id>/fea/ (ignored by git, like the CFD's work dir):
fea.json (everything), findings.json (the `cfd.model.Finding` shape), report.md and
figures/. `--summary DIR` also writes summary.md and summary.json there.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from assay2chip.cfd.model import Finding, findings_to_json  # noqa: E402
from assay2chip.fea import report  # noqa: E402
from assay2chip.fea.analyse import ChipAnalysis, chip_grid  # noqa: E402

WORK = ROOT / "assay2chip" / "work"
VALIDATION = ROOT / "docs" / "fea" / "validation.json"
#: The chips the FEA summary covers: every chip that was printed for the demo or that a
#: module design is built on, plus the thin-lid and pillar-array chips.
KEY_CHIPS = ("module1_v1", "module3_v1_translated", "module4_v1", "module5_v1",
             "module1_target_v1", "cell_prep_v1", "spc_demo_v1", "sctip_spc_v1",
             "ipsc_to_mgl_chip_v1", "demo_small_c1")


def load_validation() -> dict | None:
    try:
        return json.loads(VALIDATION.read_text())
    except (OSError, ValueError):
        return None


def _jsonable(obj):
    import numpy as np

    if isinstance(obj, dict):
        return {str(k): _jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_jsonable(v) for v in obj]
    if isinstance(obj, (np.floating, float)):
        f = float(obj)
        return f if np.isfinite(f) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, np.bool_):
        return bool(obj)
    return obj


def run_chip(chip_path: Path | str, *, out_dir: Path | None = None, verbose: bool = True,
             **kwargs) -> dict:
    from assay2chip.fea.figures import write_target_figures

    chip_path = Path(chip_path)
    log = (lambda m: print(m, flush=True)) if verbose else None
    if verbose:
        print(f"FEA {chip_path}", flush=True)
    analysis = ChipAnalysis(chip_path, log=log, **kwargs).run()
    out_dir = out_dir or (WORK / analysis.chip_id / "fea")
    out_dir.mkdir(parents=True, exist_ok=True)
    figures = []
    try:
        figures = write_target_figures(analysis, out_dir / "figures")
    except Exception as exc:  # a figure is never worth losing the results for
        analysis.assumptions.append(f"figures not written: {type(exc).__name__}: {exc}")
    data = _jsonable(analysis.to_dict())
    validation = load_validation()
    data["validation"] = report.validation_line(validation)
    (out_dir / "fea.json").write_text(json.dumps(data, indent=2) + "\n")
    (out_dir / "findings.json").write_text(
        json.dumps(_jsonable(findings_to_json(analysis.findings)), indent=2) + "\n")
    (out_dir / "report.md").write_text(report.chip_markdown(data, validation, figures))
    if verbose:
        print(f"  -> {out_dir.relative_to(ROOT) if out_dir.is_relative_to(ROOT) else out_dir} "
              f"({len(analysis.findings)} findings, {analysis.seconds:.0f}s)", flush=True)
    return data


def rereport(chip_path: Path | str) -> dict:
    """Rewrite one chip's report.md from its saved fea.json (the validation may be newer)."""
    chip_id = json.loads(Path(chip_path).read_text()).get("id") or Path(chip_path).stem
    out_dir = WORK / chip_id / "fea"
    data = json.loads((out_dir / "fea.json").read_text())
    validation = load_validation()
    data["validation"] = report.validation_line(validation)
    figures = sorted(f.name for f in (out_dir / "figures").glob("*.png")) \
        if (out_dir / "figures").exists() else []
    (out_dir / "fea.json").write_text(json.dumps(data, indent=2) + "\n")
    (out_dir / "report.md").write_text(report.chip_markdown(data, validation, figures))
    return data


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--chip", action="append", default=[], help="chip/<id>.json (repeatable)")
    ap.add_argument("--key", action="store_true", help="the KEY_CHIPS set")
    ap.add_argument("--targets", nargs="*", help="feature ids (default: widest chambers)")
    ap.add_argument("--n-targets", type=int, default=2)
    ap.add_argument("--h-fine", type=float, default=0.05, help="fine cell size, mm")
    ap.add_argument("--no-bond", action="store_true", help="skip the coupled bond criterion")
    ap.add_argument("--summary", type=Path, help="write summary.md and summary.json here")
    ap.add_argument("--rereport", action="store_true",
                    help="rewrite report.md and the summary from saved fea.json, no solving")
    ap.add_argument("--quiet", action="store_true")
    args = ap.parse_args(argv)
    paths = [Path(p) for p in args.chip]
    if args.key:
        paths += [ROOT / "chip" / f"{c}.json" for c in KEY_CHIPS]
    if not paths:
        ap.error("give --chip or --key")
    results = []
    t0 = time.monotonic()
    for p in paths:
        if args.rereport:
            try:
                results.append(rereport(p))
            except FileNotFoundError:
                print(f"  {p}: no saved fea.json, skipped", flush=True)
            continue
        results.append(run_chip(p, targets=args.targets, n_targets=args.n_targets,
                                grid=chip_grid(args.h_fine), coupled=not args.no_bond,
                                verbose=not args.quiet))
    if args.summary:
        args.summary.mkdir(parents=True, exist_ok=True)
        validation = load_validation()
        (args.summary / "summary.md").write_text(report.summary_markdown(results, validation))
        (args.summary / "summary.json").write_text(json.dumps(
            _jsonable({"rows": report.summary_rows(results),
                       "findings": [f for d in results for f in d.get("findings", [])]}),
            indent=2) + "\n")
    print(f"done: {len(results)} chips in {time.monotonic() - t0:.0f}s", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())


__all__ = ["run_chip", "main", "KEY_CHIPS", "Finding"]
