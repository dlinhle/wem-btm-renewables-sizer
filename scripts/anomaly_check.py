"""End-to-end anomaly check using a load CSV (defaults to the factory fixture).

Runs:
  1. Load the profile and validate coverage.
  2. Summarise & auto-select the cheapest non-residential network tariff.
  3. Compute the baseline cost stack.
  4. Run year-1 evaluation under rule + LP dispatch for one mid-size system.
  5. Run a 3x3 sweep and a 20-year project replay on the best config.
  6. Apply a list of plausibility checks; print PASS/WARN/FAIL per item.

Exit code = number of FAILs (so CI can gate on it).

Usage::

    python scripts/anomaly_check.py [LOAD_CSV] [--project-life-years N]
                                    [--no-demand-tariffs]
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack
from wem_solar_bess_optimiser.cost_stack.tariff_selection import (
    select_cheapest_tariff,
)
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    BESSConfig,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from wem_solar_bess_optimiser.api import load_profile
from wem_solar_bess_optimiser.io.timeseries import (
    check_coverage,
    load_csv,
    select_most_recent_12_months,
)
from wem_solar_bess_optimiser.optimiser.replay import project_life_replay
from wem_solar_bess_optimiser.optimiser.sweep import run_sweep
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1
from wem_solar_bess_optimiser.solar.profile import synthetic_profile


# ---------------------------------------------------------------------------
# Result types
# ---------------------------------------------------------------------------


@dataclass
class Check:
    name: str
    status: str  # PASS | WARN | FAIL
    detail: str

    def render(self) -> str:
        colour = {
            "PASS": "\033[32m",   # green
            "WARN": "\033[33m",  # yellow
            "FAIL": "\033[31m",  # red
        }.get(self.status, "")
        reset = "\033[0m" if colour else ""
        return f"  {colour}{self.status:<4}{reset}  {self.name}: {self.detail}"


def _check(name: str, ok: bool, detail: str, warn: bool = False) -> Check:
    status = "PASS" if ok else ("WARN" if warn else "FAIL")
    return Check(name=name, status=status, detail=detail)


# ---------------------------------------------------------------------------
# Driver
# ---------------------------------------------------------------------------


def run_anomaly_check(
    load_csv: Path,
    project_life_years: int = 20,
    exclude_demand_tariffs: bool = False,
    tariff_override: Optional[str] = None,
) -> tuple[int, int, int]:
    """Run all checks; return (n_pass, n_warn, n_fail)."""
    checks: list[Check] = []

    print(f"\n[1/6] Loading profile: {load_csv}")
    df = load_csv_safely(load_csv, checks)
    if df is None:
        return _summarise(checks)
    load = df["kWh"]
    print(f"      -> {len(load):,} intervals, total {load.sum()/1000:.2f} MWh")

    print("\n[2/6] Auto-selecting cheapest network tariff …")
    site = SiteStandingData(tni="WMUR", voltage="LV", assumed_power_factor=0.95)
    if tariff_override:
        chosen_tariff = tariff_override
        print(f"      -> using override: {chosen_tariff}")
    else:
        sel = select_cheapest_tariff(
            load, site, fy_end=2026, exclude_demand_tariffs=exclude_demand_tariffs,
        )
        priced = [c for c in sel.candidates if c.annual_aud is not None]
        if priced:
            for c in sorted(priced, key=lambda c: c.annual_aud)[:5]:
                print(f"      {c.code:>6}  ${c.annual_aud:>12,.0f}/yr")
        chosen_tariff = sel.chosen or "RT5"
        checks.append(_check(
            "tariff_selection.has_eligible_choice",
            ok=bool(sel.chosen),
            detail=(f"chose {chosen_tariff}" if sel.chosen else
                    "no eligible tariff under current constraints — using RT5"),
            warn=not bool(sel.chosen),
        ))
        # Sanity: chosen cost is positive and not absurd.
        if priced:
            ch = next(c for c in sel.candidates if c.code == chosen_tariff)
            if ch.annual_aud is not None:
                avg = ch.annual_aud / max(load.sum(), 1)
                checks.append(_check(
                    "tariff_selection.network_avg_per_kwh",
                    0.02 < avg < 0.50,
                    f"${avg:.4f}/kWh average network cost",
                ))

    print("\n[3/6] Computing baseline cost stack …")
    cost_inputs = load_cost_stack(
        ROOT / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
    )
    baseline = compute_cost_stack(load, site, cost_inputs, tariff=chosen_tariff)
    total_kwh = float(load.sum())
    avg_per_kwh = baseline.total_aud / total_kwh
    print(f"      -> total ${baseline.total_aud:,.0f}/yr, avg ${avg_per_kwh:.4f}/kWh")

    # Component sanity.
    checks.append(_check(
        "cost_stack.total_positive",
        baseline.total_aud > 0,
        f"${baseline.total_aud:,.0f}",
    ))
    checks.append(_check(
        "cost_stack.avg_per_kwh_in_sane_band",
        0.05 < avg_per_kwh < 1.0,
        f"${avg_per_kwh:.4f}/kWh (expect 0.05-1.00)",
    ))
    for comp, val in (
        ("energy", baseline.energy_aud), ("network", baseline.network_aud),
        ("lgc", baseline.lgc_aud), ("stc", baseline.stc_aud),
        ("ess", baseline.ess_aud), ("market_fees", baseline.market_fees_aud),
    ):
        checks.append(_check(
            f"cost_stack.{comp}_nonneg",
            val >= 0,
            f"${val:,.0f}",
        ))
    checks.append(_check(
        "cost_stack.ircr_methodology_present",
        bool(baseline.methodology.get("ircr", {}).get("by_cap_year")),
        "IRCR by_cap_year populated",
    ))

    print("\n[4/6] Year-1 evaluation (solar 150 kW, BESS 200 kWh) …")
    solar = SolarConfig(dc_kw=150.0, inverter_kw=120.0, profile_source="user_csv")
    bess = BESSConfig(power_kw=50.0, energy_kwh=200.0)
    solar_prof = synthetic_profile(load.index, annual_kwh_per_kw=1650.0)
    y1 = evaluate_year1(
        solar, bess, load, solar_prof, site, cost_inputs,
        tariff=chosen_tariff, dispatch="rule",
    )
    print(
        f"      -> savings ${y1.savings_year1:,.0f}/yr, "
        f"renewable {y1.renewable_penetration_year1:.1f}%, "
        f"IRCR {y1.ircr_capacity_mw:.3f} MW"
    )
    checks.append(_check(
        "year1.savings_positive",
        y1.savings_year1 > 0,
        f"${y1.savings_year1:,.0f}",
    ))
    checks.append(_check(
        "year1.renewable_pen_in_range",
        0 <= y1.renewable_penetration_year1 <= 100,
        f"{y1.renewable_penetration_year1:.1f}%",
    ))
    # Energy balance: solar_self_consumption + bess_discharge + grid_import ~ load.
    served = (
        y1.annual_solar_self_consumption_kwh
        + y1.bess_discharge_kwh.sum()
        + y1.grid_import_kwh.sum()
    )
    bal_err_pct = abs(served - total_kwh) / max(total_kwh, 1) * 100
    checks.append(_check(
        "year1.energy_balance",
        bal_err_pct < 5.0,  # 5 % slack for RTE losses + timing
        f"served - load = {bal_err_pct:.2f}%",
    ))
    # SOC respects bounds.
    soc_min = bess.soc_min * bess.energy_kwh
    soc_max = bess.soc_max * bess.energy_kwh
    checks.append(_check(
        "year1.bess_soc_within_bounds",
        (y1.bess_soc_kwh.min() >= soc_min - 1e-6) and
        (y1.bess_soc_kwh.max() <= soc_max + 1e-6),
        f"SOC in [{y1.bess_soc_kwh.min():.1f}, {y1.bess_soc_kwh.max():.1f}] kWh",
    ))
    # IRCR can legitimately be 0 for loads with no demand in the hot-season
    # (Dec-Mar) weekday 17:00-19:00 window — e.g. day-shift industrial sites
    # that have already shut down by 5 pm. Surface as WARN, not FAIL.
    ircr_ok = y1.ircr_capacity_mw >= 0
    ircr_zero = y1.ircr_capacity_mw < 1e-6
    checks.append(_check(
        "year1.ircr_capacity_nonneg",
        ircr_ok,
        (f"{y1.ircr_capacity_mw:.3f} MW"
         + (" — no demand in hot-season 17:00-19:00 weekday window"
            if ircr_zero else "")),
        warn=ircr_zero,
    ))

    print("\n[5/6] LP vs rule dispatch comparison …")
    y1_lp = evaluate_year1(
        solar, bess, load, solar_prof, site, cost_inputs,
        tariff=chosen_tariff, dispatch="lp",
    )
    diff_pct = (y1_lp.savings_year1 - y1.savings_year1) / max(y1.savings_year1, 1) * 100
    print(f"      -> LP {y1_lp.savings_year1:,.0f} vs rule {y1.savings_year1:,.0f} (delta {diff_pct:+.2f}%)")
    checks.append(_check(
        "dispatch.lp_not_worse_than_rule",
        y1_lp.savings_year1 >= y1.savings_year1 * 0.995,
        f"LP savings {y1_lp.savings_year1:,.0f} vs rule {y1.savings_year1:,.0f}",
    ))

    print(f"\n[6/6] 3x3 sweep + {project_life_years}-yr project replay …")
    fin = FinanceConfig(project_life_years=project_life_years)
    opt = OptimiserConfig(
        solar_kw_range=(0.0, 200.0, 100.0),
        bess_kwh_range=(0.0, 200.0, 100.0),
        sizing_dispatch="rule",
    )
    sweep = run_sweep(
        opt, load, solar_prof, site, cost_inputs, fin,
        project_start=pd.Timestamp("2025-07-01"), tariff=chosen_tariff,
    )
    best = sweep.best_by_objective
    print(
        f"      -> best: solar {best.year1.solar.dc_kw:.0f} kW, "
        f"BESS {best.year1.bess.energy_kwh:.0f} kWh, "
        f"NPV ${best.npv_aud:,.0f}, "
        f"IRR {(best.irr or 0)*100:.1f}%"
    )
    checks.append(_check(
        "sweep.best_npv_finite",
        np.isfinite(best.npv_aud),
        f"${best.npv_aud:,.0f}",
    ))
    zero_cfg = next(
        c for c in sweep.configs
        if c.year1.solar.dc_kw < 1 and c.year1.bess.energy_kwh < 1
    )
    checks.append(_check(
        "sweep.best_beats_zero_config",
        best.npv_aud >= zero_cfg.npv_aud,
        f"best NPV ${best.npv_aud:,.0f} vs zero ${zero_cfg.npv_aud:,.0f}",
    ))
    # WARN when the do-nothing config wins: usually means capex assumptions are
    # conservative for this load size, or the sweep range doesn't span the
    # optimum.
    zero_wins = (
        best.year1.solar.dc_kw < 1
        and best.year1.bess.energy_kwh < 1
    )
    checks.append(_check(
        "sweep.non_zero_config_pencils",
        not zero_wins,
        "best config is the do-nothing baseline -> review capex / sweep range"
        if zero_wins else f"best is solar {best.year1.solar.dc_kw:.0f} kW + BESS {best.year1.bess.energy_kwh:.0f} kWh",
        warn=zero_wins,
    ))
    checks.append(_check(
        "sweep.all_renewable_pct_in_range",
        all(0.0 <= c.year1.renewable_penetration_year1 <= 100.0 for c in sweep.configs),
        f"{len(sweep.configs)} configs",
    ))
    checks.append(_check(
        "sweep.project_life_matches",
        len(best.savings_by_year) == project_life_years,
        f"{len(best.savings_by_year)} years of savings",
    ))
    checks.append(_check(
        "sweep.all_year_savings_positive",
        all(s > 0 for s in best.savings_by_year),
        f"min ${min(best.savings_by_year):,.0f}, max ${max(best.savings_by_year):,.0f}",
    ))

    # Done.
    print("\n" + "-" * 60)
    print("Anomaly-check results")
    print("-" * 60)
    for c in checks:
        print(c.render())
    return _summarise(checks)


def load_csv_safely(path: Path, checks: list[Check]) -> pd.DataFrame | None:
    """Load a CSV or NEM12 file via the public API (content-sniffing)."""
    try:
        series = load_profile(path)
        df = series.to_frame(name="kWh")
        # Mirror attrs so downstream checks can see provenance.
        df.attrs = dict(series.attrs)
        checks.append(_check(
            "load.parseable",
            True,
            f"{path.name}" + (f" (NEM12 NMI {series.attrs.get('nmi')})"
                              if series.attrs.get('source_type') == 'NEM12' else ''),
        ))
        checks.append(_check(
            "load.duration_12_months",
            len(df) == 17_520,
            f"{len(df):,} intervals",
        ))
        return df
    except Exception as exc:
        checks.append(_check(
            "load.parseable", False,
            f"{type(exc).__name__}: {exc}",
        ))
        return None


def _summarise(checks: list[Check]) -> tuple[int, int, int]:
    n_pass = sum(1 for c in checks if c.status == "PASS")
    n_warn = sum(1 for c in checks if c.status == "WARN")
    n_fail = sum(1 for c in checks if c.status == "FAIL")
    print("-" * 60)
    print(f"  Summary: {n_pass} pass, {n_warn} warn, {n_fail} fail")
    print("-" * 60)
    return n_pass, n_warn, n_fail


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument(
        "load_csv", nargs="?",
        default=str(ROOT / "tests" / "fixtures" / "factory_500mwh_load.csv"),
    )
    ap.add_argument("--project-life-years", type=int, default=20)
    ap.add_argument("--no-demand-tariffs", action="store_true")
    ap.add_argument("--tariff", default=None, help="override auto-selection with explicit code")
    args = ap.parse_args(argv)
    _p, _w, n_fail = run_anomaly_check(
        Path(args.load_csv),
        project_life_years=args.project_life_years,
        exclude_demand_tariffs=args.no_demand_tariffs,
        tariff_override=args.tariff,
    )
    return n_fail


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
