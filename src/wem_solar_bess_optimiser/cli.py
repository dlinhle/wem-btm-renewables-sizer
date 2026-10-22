"""Agent-friendly JSON CLI: ``wem-sizer``.

Sub-commands:
  * ``select-tariff``    — pick cheapest eligible non-residential tariff
  * ``cost-stack``       — full grid-import cost stack with per-component breakdown
  * ``size``             — full sizing sweep + project-life NPV/IRR
  * ``anomaly-check``    — plausibility checks on the full pipeline (pass/warn/fail)

Every sub-command emits JSON on stdout. Errors go to stderr with a non-zero
exit code; the JSON envelope is ``{"error": "...", "kind": "..."}``.

Designed to be invoked by humans, scripts, **and AI agents**. See AGENTS.md
for an annotated tool specification.
"""
from __future__ import annotations

import argparse
import json
import sys
from dataclasses import asdict, is_dataclass
from pathlib import Path
from typing import Any

import pandas as pd

from .api import (
    DEFAULT_COST_STACK_YAML,
    compute_cost_stack,
    load_profile,
    run_sizing_sweep,
    select_tariff,
)
from .batch import run_batch


def _parse_stc_install_date(args: argparse.Namespace) -> tuple[Any, Any]:
    """Parse ``--stc-install-date YYYY-MM`` into ``(year, month)`` or ``(None, None)``.

    ``None`` means "use the default" (six months from today), resolved downstream.
    """
    raw = getattr(args, "stc_install_date", None)
    if not raw:
        return None, None
    try:
        year_s, month_s = str(raw).split("-", 1)
        year, month = int(year_s), int(month_s)
        if not 1 <= month <= 12:
            raise ValueError
    except ValueError:
        raise ValueError(f"--stc-install-date must be YYYY-MM, got {raw!r}")
    return year, month


def _to_jsonable(obj: Any) -> Any:
    """Best-effort coercion of any structure into JSON-safe primitives."""
    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj):
        return _to_jsonable(asdict(obj))
    if isinstance(obj, dict):
        return {k: _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_to_jsonable(v) for v in obj]
    if isinstance(obj, pd.Timestamp):
        return obj.isoformat()
    return str(obj)


def _emit(payload: Any) -> None:
    json.dump(_to_jsonable(payload), sys.stdout, indent=2, ensure_ascii=False)
    sys.stdout.write("\n")


def _err(kind: str, message: str) -> int:
    json.dump({"error": message, "kind": kind}, sys.stderr, indent=2)
    sys.stderr.write("\n")
    return 2


# ---------------------------------------------------------------------------
# Sub-commands
# ---------------------------------------------------------------------------


def _cmd_select_tariff(args: argparse.Namespace) -> int:
    try:
        load = load_profile(args.load, nmi=args.nmi)
        result = select_tariff(
            load,
            voltage=args.voltage,
            power_factor=args.power_factor,
            exclude_demand_tariffs=args.no_demand_tariffs,
            include_rt5_rt6=not args.exclude_rt5_rt6,
        )
        _emit(result)
        return 0
    except Exception as exc:
        return _err(type(exc).__name__, str(exc))


def _cmd_cost_stack(args: argparse.Namespace) -> int:
    try:
        load = load_profile(args.load, nmi=args.nmi)
        summary = compute_cost_stack(
            load,
            tariff=args.tariff,
            yaml_path=args.yaml or DEFAULT_COST_STACK_YAML,
            voltage=args.voltage,
            power_factor=args.power_factor,
            exclude_demand_tariffs=args.no_demand_tariffs,
            include_rt5_rt6=not args.exclude_rt5_rt6,
        )
        _emit(summary)
        return 0
    except Exception as exc:
        return _err(type(exc).__name__, str(exc))


def _cmd_size(args: argparse.Namespace) -> int:
    try:
        load = load_profile(args.load, nmi=args.nmi)
        out_dir = Path(args.output_dir) if args.output_dir else None
        progress_cb = lambda stage, msg: print(f"[{stage}] {msg}", file=sys.stderr, flush=True)
        _stc_install_year, _stc_install_month = _parse_stc_install_date(args)
        summary = run_sizing_sweep(
            load,
            solar_kw_range=tuple(args.solar_kw_range),
            bess_kwh_range=tuple(args.bess_kwh_range),
            project_life_years=args.project_life_years,
            tariff=args.tariff,
            yaml_path=args.yaml or DEFAULT_COST_STACK_YAML,
            voltage=args.voltage,
            power_factor=args.power_factor,
            sizing_dispatch=args.dispatch,
            output_dir=out_dir,
            exclude_demand_tariffs=args.no_demand_tariffs,
            include_rt5_rt6=not args.exclude_rt5_rt6,
            load_path=args.load,
            solar_azimuth_deg=args.azimuth,
            solar_profile_path=args.solar_profile,
            solar_profile_base_kwp=args.solar_profile_base_kwp,
            coupling=args.coupling,
            workers=args.workers,
            auto_range=bool(getattr(args, "auto_range", False)),
            coarse_refine=bool(getattr(args, "coarse_refine", False)),
            coarse_step_multiplier=int(getattr(args, "coarse_step_multiplier", 4)),
            refine_top_n=int(getattr(args, "refine_top_n", 10)),
            refine_window_steps=int(getattr(args, "refine_window_steps", 1)),
            per_cell_tariff=not bool(getattr(args, "no_per_cell_tariff", False)),
            grid_import_cost_multiplier=float(
                getattr(args, "grid_import_cost_multiplier", 1.0) or 1.0
            ),
            capex_bess_per_kwh=(
                float(getattr(args, "capex_bess_per_kwh", None))
                if getattr(args, "capex_bess_per_kwh", None) is not None else None
            ),
            stc_install_year=_stc_install_year,
            stc_install_month=_stc_install_month,
            lp_grid_charge=not bool(getattr(args, "no_grid_charge", False)),
            lp_network_signal=not bool(getattr(args, "no_network_signal", False)),
            progress=progress_cb,
        )
        _emit(summary)
        return 0
    except Exception as exc:
        return _err(type(exc).__name__, str(exc))


def _cmd_anomaly_check(args: argparse.Namespace) -> int:
    # Delegated to scripts/anomaly_check.py — but for JSON output we duplicate
    # a slim version here rather than parsing the human-formatted output.
    import importlib

    try:
        mod = importlib.import_module("scripts.anomaly_check")  # type: ignore
    except ModuleNotFoundError:
        # Fall back: load from file path next to the package.
        root = Path(__file__).resolve().parent.parent.parent
        anom = root / "scripts" / "anomaly_check.py"
        if not anom.exists():
            return _err("FileNotFoundError", f"anomaly_check.py not found at {anom}")
        import importlib.util as _u
        spec = _u.spec_from_file_location("anomaly_check", anom)
        mod = _u.module_from_spec(spec)
        assert spec.loader
        spec.loader.exec_module(mod)
    # Run with stdout captured.
    n_pass, n_warn, n_fail = mod.run_anomaly_check(
        Path(args.load),
        project_life_years=args.project_life_years,
        exclude_demand_tariffs=args.no_demand_tariffs,
        tariff_override=args.tariff,
    )
    _emit({
        "pass": n_pass,
        "warn": n_warn,
        "fail": n_fail,
    })
    return 0 if n_fail == 0 else 1


# ---------------------------------------------------------------------------
# argparse wiring
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    ap = argparse.ArgumentParser(prog="wem-sizer", description=__doc__)
    sub = ap.add_subparsers(dest="cmd", required=True)

    def _add_load(p: argparse.ArgumentParser) -> None:
        p.add_argument("--load", required=True, help="path to load CSV or NEM12 file")
        p.add_argument("--nmi", default=None, help="NEM12 only: NMI to select")
        p.add_argument("--voltage", default="LV", choices=["LV", "HV"])
        p.add_argument(
            "--power-factor", type=float, default=0.9,
            help="assumed power factor (default 0.9). Used to estimate kVA "
                 "from measured kW when actual kVA channel data is not "
                 "supplied. Has no effect on kW-billed tariffs (RT19, RT37).",
        )
        p.add_argument("--no-demand-tariffs", action="store_true",
                       help="exclude metered/contract demand tariffs from auto-selection")
        p.add_argument(
            "--exclude-rt5-rt6", action="store_true",
            help="exclude the RT5/RT6 metered demand tariffs from auto-selection. "
                 "Recommended when the load is forecast or synthetic — RT5/RT6 step "
                 "their daily fixed charge by the rolling 12-month peak kVA, which "
                 "is unreliable on non-metered data. RT5/RT6 are included by default.",
        )

    ps = sub.add_parser("select-tariff", help="pick cheapest eligible non-residential tariff")
    _add_load(ps)
    ps.set_defaults(func=_cmd_select_tariff)

    pc = sub.add_parser("cost-stack", help="full grid-import cost stack breakdown")
    _add_load(pc)
    pc.add_argument("--tariff", default=None,
                    help="override auto-selection with explicit tariff code")
    pc.add_argument("--yaml", default=None, help="cost-stack YAML override")
    pc.set_defaults(func=_cmd_cost_stack)

    pz = sub.add_parser("size", help="sizing sweep + project-life NPV/IRR")
    _add_load(pz)
    pz.add_argument("--tariff", default=None)
    pz.add_argument("--yaml", default=None)
    pz.add_argument("--project-life-years", type=int, default=20)
    pz.add_argument("--solar-kw-range", nargs=3, type=float,
                    metavar=("MIN", "MAX", "STEP"), default=[0.0, 500.0, 50.0])
    pz.add_argument("--bess-kwh-range", nargs=3, type=float,
                    metavar=("MIN", "MAX", "STEP"), default=[0.0, 500.0, 50.0])
    pz.add_argument(
        "--dispatch", default="lp", choices=["rule", "lp"],
        help="BESS dispatch model. 'lp' (default) is a perfect-foresight LP "
             "that shaves the IRCR-setting peak-window imports (the dominant "
             "BESS value driver); 'rule' is the faster heuristic reserve.",
    )
    pz.add_argument("--output-dir", default=None,
                    help="if given, write CSV/HTML/PDF + calendar_map.csv here")
    pz.add_argument(
        "--azimuth", type=int, default=0,
        help="solar array azimuth in degrees (0 = North, 90 = East, etc.). "
             "Selects the closest solar_base_data/<az>/ helioscope CSV. "
             "Ignored when --solar-profile is given.",
    )
    pz.add_argument(
        "--solar-profile", default=None,
        help="path to a specific helioscope CSV "
             "(typically inputs/solar_profiles/<file>.csv). "
             "Takes priority over --azimuth.",
    )
    pz.add_argument(
        "--solar-profile-base-kwp", type=float, default=100.0,
        help="DC kWp the supplied helioscope CSV represents (default 100).",
    )
    pz.add_argument(
        "--coupling", default="AC", choices=["AC", "DC"],
        help="Solar + BESS coupling topology (default AC).",
    )
    pz.add_argument(
        "--workers", type=int, default=1,
        help="Parallel worker processes for the sweep grid (default 1 = serial). "
             "Each (solar, BESS) cell is independent, so scaling is near-linear "
             "up to physical cores. Use 0 or 1 to disable.",
    )
    pz.add_argument(
        "--auto-range", action="store_true",
        help="Auto-pick --solar-kw-range and --bess-kwh-range from the load "
             "profile (solar max ≈ peak demand, bess max ≈ peak × 2h, "
             "step 50). Overrides the explicit range arguments.",
    )
    pz.add_argument(
        "--coarse-refine", action="store_true",
        help="Two-stage sweep: a coarse first pass (step × --coarse-step-multiplier) "
             "then a fine refine pass only around the top --refine-top-n NPV-positive "
             "coarse cells. Cuts cell count by ~40-60%% on typical batches; risk is "
             "missing an optimum in a flat NPV valley between coarse points.",
    )
    pz.add_argument(
        "--coarse-step-multiplier", type=int, default=4,
        help="Coarse-step multiplier when --coarse-refine is set (default 4 — i.e. "
             "coarse step is 4× the fine step).",
    )
    pz.add_argument(
        "--refine-top-n", type=int, default=10,
        help="Number of NPV-positive coarse winners to refine around (default 10).",
    )
    pz.add_argument(
        "--refine-window-steps", type=int, default=1,
        help="Refine window radius in coarse-step units around each winner "
             "(default 1 — explores ±1 coarse step at fine resolution).",
    )
    pz.add_argument(
        "--no-per-cell-tariff", action="store_true",
        help="Disable per-cell tariff re-selection. By default each sized "
             "cell re-picks the cheapest eligible tariff for its post-"
             "dispatch residual grid_import (captures the tariff-switch "
             "benefit when a system flattens kVA off a demand tariff). "
             "Use this flag to lock every cell to the project-level "
             "baseline-optimal tariff instead.",
    )
    pz.add_argument(
        "--grid-import-cost-multiplier", type=float, default=1.0,
        help="Sensitivity scalar applied to every grid-import cost stack "
             "component (energy, network, IRCR, ESS, market fees, LGC, STC, "
             "renewable product, losses uplift). Export revenue is NOT scaled. "
             "Baseline and with-system bills use the same multiplier so savings "
             "stay apples-to-apples. Default 1.0 (no stress). Use 1.30 for "
             "+30%%, 0.70 for -30%%, etc.",
    )
    pz.add_argument(
        "--capex-bess-per-kwh", type=float, default=None,
        help="Flat override for BESS energy capex ($/kWh). Default uses the "
             "size-tiered schedule ($1000/kWh at or below 400 kWh, $800/kWh above).",
    )
    pz.add_argument(
        "--stc-install-date", default=None, metavar="YYYY-MM",
        help="Assumed BESS install month, which sets the CER STC deeming factor. "
             "Default is six months from today.",
    )
    pz.add_argument(
        "--no-grid-charge", action="store_true",
        help="LP dispatch only: restrict battery charging to solar surplus. By "
             "default the LP may charge from the grid whenever that lowers the "
             "year's cost.",
    )
    pz.add_argument(
        "--no-network-signal", action="store_true",
        help="LP dispatch only: dispatch on the volumetric price and IRCR term "
             "alone, without the network tariff's time-of-use energy rate and "
             "demand charge in the objective.",
    )
    pz.set_defaults(func=_cmd_size)

    pa = sub.add_parser("anomaly-check", help="run plausibility checks on the full pipeline")
    pa.add_argument("--load", required=True)
    pa.add_argument("--project-life-years", type=int, default=20)
    pa.add_argument("--no-demand-tariffs", action="store_true")
    pa.add_argument("--tariff", default=None)
    pa.set_defaults(func=_cmd_anomaly_check)

    pb = sub.add_parser("batch", help="iterate batch_inputs/ projects → batch_outputs/<batch>/")
    pb.add_argument("--batch-inputs", default="batch_inputs", help="root folder of project subdirs")
    pb.add_argument("--batch-outputs", default="batch_outputs", help="where to write the run")
    pb.add_argument("--name", default=None, help="batch name (default random adjective-animal)")
    pb.add_argument("--project-life-years", type=int, default=20)
    pb.add_argument("--solar-kw-range", nargs=3, type=float,
                    metavar=("MIN", "MAX", "STEP"), default=[0.0, 500.0, 50.0])
    pb.add_argument("--bess-kwh-range", nargs=3, type=float,
                    metavar=("MIN", "MAX", "STEP"), default=[0.0, 500.0, 50.0])
    pb.add_argument(
        "--dispatch", default="lp", choices=["rule", "lp"],
        help="BESS dispatch model for every project. 'lp' (default) is a "
             "perfect-foresight LP that shaves the IRCR-setting peak-window "
             "imports (the dominant BESS value driver); 'rule' is the faster "
             "heuristic reserve.",
    )
    pb.add_argument("--voltage", default="LV", choices=["LV", "HV"])
    pb.add_argument(
        "--power-factor", type=float, default=0.9,
        help="assumed power factor (default 0.9). Used to estimate kVA from "
             "kW when no actual kVA data is provided.",
    )
    pb.add_argument("--no-demand-tariffs", action="store_true")
    pb.add_argument(
        "--exclude-rt5-rt6", action="store_true",
        help="exclude RT5/RT6 metered demand tariffs from auto-selection "
             "for every project. Recommended when batch loads are forecast/synthetic.",
    )
    pb.add_argument(
        "--workers", type=int, default=1,
        help="Parallel worker processes for each project's sweep grid (default 1).",
    )
    pb.add_argument(
        "--no-auto-range", action="store_true",
        help="Disable per-project auto-suggestion of --solar-kw-range and "
             "--bess-kwh-range. By default the batch CLI scales the sweep "
             "grid per-site to peak demand × 2h BESS, which keeps each "
             "project's sweep tight.",
    )
    pb.add_argument(
        "--coarse-refine", action="store_true",
        help="Per-project two-stage sweep: coarse first pass, then refine the "
             "top --refine-top-n NPV-positive cells at fine resolution. "
             "Same trade-offs as the `size` subcommand's --coarse-refine flag.",
    )
    pb.add_argument("--coarse-step-multiplier", type=int, default=4)
    pb.add_argument("--refine-top-n", type=int, default=10)
    pb.add_argument("--refine-window-steps", type=int, default=1)
    pb.add_argument(
        "--no-grid-charge", action="store_true",
        help="LP dispatch only: restrict battery charging to solar surplus. By "
             "default the LP may charge from the grid whenever that lowers the "
             "year's cost.",
    )
    pb.add_argument(
        "--no-network-signal", action="store_true",
        help="LP dispatch only: dispatch on the volumetric price and IRCR term "
             "alone, without the network tariff's time-of-use energy rate and "
             "demand charge in the objective.",
    )
    pb.add_argument(
        "--no-per-cell-tariff", action="store_true",
        help="Disable per-cell tariff re-selection across the batch. See "
             "the `size` subcommand for full semantics. Per-cell tariff "
             "is on by default — each sized cell re-picks its own cheapest "
             "tariff on the residual grid_import.",
    )
    pb.add_argument(
        "--grid-import-cost-multiplier", type=float, default=1.0,
        help="Sensitivity scalar applied to every project's grid-import cost "
             "stack components (energy, network, IRCR, ESS, market fees, LGC, "
             "STC, renewable product, losses uplift). Export revenue is NOT "
             "scaled. Baseline and with-system bills use the same multiplier "
             "so savings stay apples-to-apples. Default 1.0 (no stress). Use "
             "1.30 for +30%%, 0.70 for -30%%, etc.",
    )
    pb.add_argument(
        "--capex-bess-per-kwh", type=float, default=None,
        help="Override BESS energy capex ($/kWh) across the batch.",
    )
    pb.add_argument(
        "--stc-install-date", default=None, metavar="YYYY-MM",
        help="Assumed BESS install month for every project, which sets the CER "
             "STC deeming factor. Default is six months from today.",
    )
    pb.set_defaults(func=_cmd_batch)

    return ap


def _cmd_batch(args: argparse.Namespace) -> int:
    try:
        batch_inputs = Path(args.batch_inputs).resolve()
        batch_outputs = Path(args.batch_outputs).resolve()
        batch_outputs.mkdir(parents=True, exist_ok=True)
        _stc_install_year, _stc_install_month = _parse_stc_install_date(args)
        result = run_batch(
            batch_inputs=batch_inputs,
            batch_outputs=batch_outputs,
            batch_name=args.name,
            solar_kw_range=tuple(args.solar_kw_range),
            bess_kwh_range=tuple(args.bess_kwh_range),
            project_life_years=args.project_life_years,
            voltage=args.voltage,
            power_factor=args.power_factor,
            dispatch=args.dispatch,
            exclude_demand_tariffs=args.no_demand_tariffs,
            include_rt5_rt6=not args.exclude_rt5_rt6,
            workers=args.workers,
            auto_range=not bool(getattr(args, "no_auto_range", False)),
            coarse_refine=bool(getattr(args, "coarse_refine", False)),
            coarse_step_multiplier=int(getattr(args, "coarse_step_multiplier", 4)),
            refine_top_n=int(getattr(args, "refine_top_n", 10)),
            refine_window_steps=int(getattr(args, "refine_window_steps", 1)),
            per_cell_tariff=not bool(getattr(args, "no_per_cell_tariff", False)),
            grid_import_cost_multiplier=float(
                getattr(args, "grid_import_cost_multiplier", 1.0) or 1.0
            ),
            capex_bess_per_kwh=(
                float(getattr(args, "capex_bess_per_kwh", None))
                if getattr(args, "capex_bess_per_kwh", None) is not None else None
            ),
            stc_install_year=_stc_install_year,
            stc_install_month=_stc_install_month,
            lp_grid_charge=not bool(getattr(args, "no_grid_charge", False)),
            lp_network_signal=not bool(getattr(args, "no_network_signal", False)),
            progress=lambda stage, msg: print(f"[{stage}] {msg}", file=sys.stderr, flush=True),
        )
    except Exception as exc:  # noqa: BLE001
        return _err(type(exc).__name__, str(exc))
    _emit({
        "batch_name": result.batch_name,
        "batch_dir": str(result.batch_dir),
        "started_at": result.started_at,
        "finished_at": result.finished_at,
        "n_projects": len(result.projects),
        "succeeded": sum(1 for p in result.projects if p.success),
        "failed": sum(1 for p in result.projects if not p.success),
        "summary_html": str(result.batch_dir / "batch_summary.html"),
        "summary_pdf": str(result.batch_dir / "batch_summary.pdf"),
        "index_json": str(result.batch_dir / "batch_index.json"),
        "projects": [
            {
                "name": p.name, "success": p.success,
                "output_dir": str(p.output_dir),
                "best_npv_aud": p.best_npv_aud,
                "best_solar_kw": p.best_solar_kw,
                "best_bess_kwh": p.best_bess_kwh,
                "error": p.error,
            }
            for p in result.projects
        ],
    })
    return 0 if all(p.success for p in result.projects) else 1


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    return args.func(args)


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
