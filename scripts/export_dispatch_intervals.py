"""Export the half-hourly solar and battery dispatch for one configuration.

The sizing scripts report annual totals; this writes the underlying interval
series so the dispatch can be inspected directly. Solar generation and battery
flows are separate columns, and charge and discharge are separate positive
columns rather than one signed column, so neither direction is ambiguous.

Dispatch is the LP, whose objective is grid-import cost including the IRCR
peak-shave term -- i.e. the battery is charged and discharged to minimise what
the site pays the grid, not to maximise self-consumption.

    python scripts/export_dispatch_intervals.py --load <run>/l56_portfolio_load.csv \\
        --solar-kwp 845 --bess-kwh 450 --bess-kw 225 --tariff RT6 \\
        --yaml inputs/l56_actualised_with_maker/cost_stack_l56.yaml \\
        --out <run>/dispatch_intervals_845kWp.csv
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig, SiteStandingData, SolarConfig,
)
from wem_solar_bess_optimiser.io.timeseries import load_csv  # noqa: E402
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402

COLUMNS = [
    "Interval_Start", "site_load_kwh", "solar_generation_kwh",
    "bess_charge_kwh", "bess_discharge_kwh",
    "bess_soc_start_kwh", "bess_soc_end_kwh",
    "grid_import_kwh", "grid_export_kwh", "solar_curtailed_kwh", "net_site_kwh",
]


def build(load: pd.Series, *, solar_kwp: float, bess_kwh: float, bess_kw: float,
          dc_ac: float, azimuth: int, tariff: str, yaml_path: Path,
          soc_min: float, soc_max: float) -> tuple[pd.DataFrame, dict]:
    profile = helioscope_profile(azimuth, target_index=load.index)
    solar = SolarConfig(dc_kw=solar_kwp, inverter_kw=solar_kwp / dc_ac,
                        profile_source="user_csv", coupling="AC")
    bess = BESSConfig(energy_kwh=bess_kwh, power_kw=bess_kw,
                      soc_min=soc_min, soc_max=soc_max)
    site = SiteStandingData(tni="X", voltage="LV", assumed_power_factor=0.9)
    cost_inputs = load_cost_stack(yaml_path)

    # evaluate_year1 takes the RAW profile (kWh per kW DC); it applies derate,
    # degradation and inverter clipping itself. Passing AC output here would
    # scale by the array size twice.
    y1 = evaluate_year1(solar, bess, load, profile, site, cost_inputs,
                        tariff=tariff, dispatch="lp", pf=0.9,
                        auto_pick_scenario_tariff=False)

    curt = y1.curtailed_kwh
    if curt is None:
        curt = pd.Series(0.0, index=load.index)
    df = pd.DataFrame({
        "site_load_kwh": load,
        "solar_generation_kwh": y1.solar_ac_kwh,
        "bess_charge_kwh": y1.bess_charge_kwh,
        "bess_discharge_kwh": y1.bess_discharge_kwh,
        # dispatch_lp constrains s[0] = initial + eta*c[0] - d[0]/eta, so the
        # solved series is the SoC at the END of each interval. Labelling it
        # with the interval start would put it one interval early against
        # everything else in the row.
        "bess_soc_end_kwh": y1.bess_soc_kwh,
        "grid_import_kwh": y1.grid_import_kwh,
        "grid_export_kwh": y1.grid_export_kwh,
        "solar_curtailed_kwh": curt,
    })
    initial_soc = bess.initial_soc * bess_kwh
    df["bess_soc_start_kwh"] = df["bess_soc_end_kwh"].shift(1).fillna(initial_soc)
    df["net_site_kwh"] = df["grid_import_kwh"] - df["grid_export_kwh"]
    df = df[["site_load_kwh", "solar_generation_kwh", "bess_charge_kwh",
             "bess_discharge_kwh", "bess_soc_start_kwh", "bess_soc_end_kwh",
             "grid_import_kwh", "grid_export_kwh", "solar_curtailed_kwh",
             "net_site_kwh"]]

    # ---- invariants -------------------------------------------------------
    bal = (df["site_load_kwh"] + df["bess_charge_kwh"] + df["grid_export_kwh"]
           + df["solar_curtailed_kwh"]
           - df["solar_generation_kwh"] - df["bess_discharge_kwh"]
           - df["grid_import_kwh"])
    max_err = float(bal.abs().max())
    if max_err > 1e-6:
        raise AssertionError("energy balance does not close: max error %.3g kWh" % max_err)
    if df.isna().any().any():
        raise AssertionError("NaNs in the dispatch series")
    if not df.index.is_monotonic_increasing or df.index.has_duplicates:
        raise AssertionError("index is not monotonic and unique")
    lo, hi = soc_min * bess_kwh, soc_max * bess_kwh
    if bess_kwh > 0 and (df["bess_soc_end_kwh"].min() < lo - 1e-6
                         or df["bess_soc_end_kwh"].max() > hi + 1e-6):
        raise AssertionError("state of charge left the %.0f-%.0f kWh window" % (lo, hi))
    # The state-of-charge recurrence itself, which the energy balance alone
    # does not pin down.
    eta = bess.rte_one_way
    soc_resid = ((df["bess_soc_end_kwh"] - df["bess_soc_start_kwh"])
                 - (eta * df["bess_charge_kwh"] - df["bess_discharge_kwh"] / eta))
    soc_err = float(soc_resid.abs().max())
    if soc_err > 1e-5:
        raise AssertionError("SoC recurrence does not close: max error %.3g kWh" % soc_err)
    both = int(((df["bess_charge_kwh"] > 1e-9) & (df["bess_discharge_kwh"] > 1e-9)).sum())

    gen = float(df["solar_generation_kwh"].sum())
    summary = {
        "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
        "solar_kwp": solar_kwp, "inverter_kw": solar_kwp / dc_ac, "dc_ac_ratio": dc_ac,
        "azimuth": azimuth, "bess_kwh": bess_kwh, "bess_kw": bess_kw,
        "soc_window_kwh": [lo, hi], "tariff": tariff,
        "dispatch": "lp (minimise grid import cost, incl. IRCR peak shave)",
        "intervals": int(len(df)),
        "window": [str(df.index[0]), str(df.index[-1])],
        "site_load_mwh": float(df["site_load_kwh"].sum()) / 1000.0,
        "site_peak_kw": float(df["site_load_kwh"].max() * 2),
        "solar_generation_mwh": gen / 1000.0,
        "solar_yield_kwh_per_kwp": gen / solar_kwp if solar_kwp else 0.0,
        "solar_peak_kw": float(df["solar_generation_kwh"].max() * 2),
        "solar_curtailed_mwh": float(df["solar_curtailed_kwh"].sum()) / 1000.0,
        "grid_export_mwh": float(df["grid_export_kwh"].sum()) / 1000.0,
        "grid_import_mwh": float(df["grid_import_kwh"].sum()) / 1000.0,
        "grid_import_peak_kw": float(df["grid_import_kwh"].max() * 2),
        "bess_charge_mwh": float(df["bess_charge_kwh"].sum()) / 1000.0,
        "bess_discharge_mwh": float(df["bess_discharge_kwh"].sum()) / 1000.0,
        "bess_throughput_mwh": float(y1.annual_bess_throughput_kwh) / 1000.0,
        "bess_cycles": float(y1.bess_cycles_year1),
        "bess_round_trip_realised_pct": (
            100.0 * float(df["bess_discharge_kwh"].sum())
            / max(float(df["bess_charge_kwh"].sum()), 1e-9)),
        "solar_absorbed_mwh": float(y1.annual_solar_absorbed_kwh) / 1000.0,
        "absorption_pct": (100.0 * y1.annual_solar_absorbed_kwh / gen) if gen else 0.0,
        "renewable_penetration_pct": float(y1.renewable_penetration_year1),
        "energy_balance_max_error_kwh": max_err,
        "soc_recurrence_max_error_kwh": soc_err,
        "soc_start_kwh": float(df["bess_soc_start_kwh"].iloc[0]),
        "soc_final_kwh": float(df["bess_soc_end_kwh"].iloc[-1]),
        "stored_energy_delta_kwh": float(df["bess_soc_end_kwh"].iloc[-1]
                                         - df["bess_soc_start_kwh"].iloc[0]),
        "one_way_efficiency": eta,
        "round_trip_note": (
            "realised round trip differs from eta^2 because the battery does "
            "not end the year at the state of charge it started at"),
        "intervals_charging_and_discharging": both,
        "resolution_note": (
            "The site load is half-hourly, but the off-site component was supplied "
            "hourly and expanded by halving each hour. That component is therefore "
            "flat within the hour, so the battery sees a smoother load than reality "
            "and its modelled peak-shaving value is, if anything, conservative."),
    }
    return df, summary


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--load", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--summary-out", type=Path, default=None)
    p.add_argument("--solar-kwp", type=float, required=True)
    p.add_argument("--bess-kwh", type=float, default=450.0)
    p.add_argument("--bess-kw", type=float, default=225.0)
    p.add_argument("--dc-ac-ratio", type=float, default=1.3)
    p.add_argument("--azimuth", type=int, default=0)
    p.add_argument("--tariff", default="RT6")
    p.add_argument("--yaml", type=Path, default=DEFAULT_COST_STACK_YAML)
    p.add_argument("--soc-min", type=float, default=0.10)
    p.add_argument("--soc-max", type=float, default=0.90)
    p.add_argument("--decimals", type=int, default=6)
    a = p.parse_args(argv)

    load = load_csv(a.load)["kWh"]
    df, summary = build(load, solar_kwp=a.solar_kwp, bess_kwh=a.bess_kwh,
                        bess_kw=a.bess_kw, dc_ac=a.dc_ac_ratio, azimuth=a.azimuth,
                        tariff=a.tariff, yaml_path=a.yaml,
                        soc_min=a.soc_min, soc_max=a.soc_max)
    summary["load_file"] = str(a.load)

    out = df.round(a.decimals).reset_index()
    out.columns = COLUMNS
    a.out.parent.mkdir(parents=True, exist_ok=True)
    out.to_csv(a.out, index=False, lineterminator="\n")
    spath = a.summary_out or a.out.with_suffix(".summary.json")
    spath.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")

    s, say = summary, print
    say("=" * 86)
    say("Dispatch intervals  |  %.0f kWp solar + %.0f kWh / %.0f kW BESS  |  tariff %s"
        % (s["solar_kwp"], s["bess_kwh"], s["bess_kw"], s["tariff"]))
    say("=" * 86)
    say("%-32s %s .. %s (%s intervals)"
        % ("window", s["window"][0][:16], s["window"][1][:16], format(s["intervals"], ",")))
    say("%-32s %9.1f MWh   peak %7.1f kW" % ("site load", s["site_load_mwh"], s["site_peak_kw"]))
    say("%-32s %9.1f MWh   peak %7.1f kW   %.0f kWh/kWp"
        % ("solar generation", s["solar_generation_mwh"], s["solar_peak_kw"],
           s["solar_yield_kwh_per_kwp"]))
    say("%-32s %9.1f MWh" % ("  of which absorbed", s["solar_absorbed_mwh"]))
    say("%-32s %9.1f MWh exported, %.1f MWh curtailed"
        % ("  spilled", s["grid_export_mwh"], s["solar_curtailed_mwh"]))
    say("%-32s %9.1f MWh in, %.1f MWh out (%.1f%% round trip, %.1f cycles)"
        % ("BESS", s["bess_charge_mwh"], s["bess_discharge_mwh"],
           s["bess_round_trip_realised_pct"], s["bess_cycles"]))
    say("%-32s %9.1f MWh   peak %7.1f kW"
        % ("grid import", s["grid_import_mwh"], s["grid_import_peak_kw"]))
    say("%-32s %9.1f%%" % ("renewable penetration", s["renewable_penetration_pct"]))
    say("")
    say("energy balance closes to %.2e kWh on every interval; %d intervals charge and "
        "discharge together" % (s["energy_balance_max_error_kwh"],
                                s["intervals_charging_and_discharging"]))
    say("")
    say("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    say("wrote %s" % spath)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
