"""Scenario engine for the BTM BESS policy paper (SWIS C&I, FY2027).

Per load archetype (flat / logistics / manufacturing, all ~500 kW peak):
  B0      no solar, no BESS                      (baseline bill)
  B1(k)   no solar, BESS k kWh, grid-charge ON   (battery-only case)
  S0      500 kW sunk solar, no BESS             (solar-only counterfactual)
  S1(k)   solar + BESS, grid-charge OFF          (isolates solar shifting)
  S2(k)   solar + BESS, grid-charge ON           (headline case)

BESS: k in {200,400,600,800,1000} kWh nameplate, 2-h duration, $800/kWh.
Retail: 3-part TOU — peak 15.3 c/kWh 15:00-21:00 all days, shoulder 10.1 c/kWh
08:00-15:00, off-peak 13.39 c/kWh otherwise. Network: cheapest eligible WP
tariff (2026-27 price list), re-selected on the residual import series.

Writes scripts/policy_paper/results.json.
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.bess.dispatch_lp import dispatch_lp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import network as network_mod  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import wp_tariff_reference as wp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.stack import (  # noqa: E402
    apply_losses,
    compute_cost_stack,
    energy_cost_series,
    ess_cost_series,
    lgc_cost_series,
    market_fees_cost_series,
    renewable_product_cost_series,
    stc_cost_series,
)
from wem_solar_bess_optimiser.cost_stack.tariff_selection import select_cheapest_tariff  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig,
    EnergyPricing,
    FYRateSeries,
    SiteStandingData,
    SolarConfig,
    TOUWindowSeries,
)
from wem_solar_bess_optimiser.optimiser.year1 import _ircr_lp_signal  # noqa: E402
from wem_solar_bess_optimiser.solar.model import year_ac_output  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402
from wem_solar_bess_optimiser.utils.intervals import resolve_rate  # noqa: E402

DATA_DIR = Path(__file__).resolve().parent / "data"
OUT_PATH = Path(__file__).resolve().parent / "results.json"
DEFAULT_YAML = REPO / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"

FY_END = 2027
CAP_YEAR = 2027
BESS_SIZES = [200, 400, 600, 800, 1000]
REF_SIZE = 400
CAPEX_PER_KWH = 800.0
SOLAR_DC_KW = 500.0
SOLAR_INV_KW = 400.0
PAYBACK_THRESHOLD_YEARS = 4.0
SECONDARY_THRESHOLD_YEARS = 3.0
# IRCR savings lag the install by ~1 year on average: the battery must first
# shave a Hot Season's peak intervals, and the resulting lower reserve-capacity
# obligation then flows through to charges in the following capacity year.
IRCR_DELAY_YEARS = 1.0

# Retail 3-part TOU, $/MWh, first match wins (off-peak is the catch-all).
TOU_RETAIL = [
    ("peak", "15:00", "21:00", 153.0),
    ("shoulder", "08:00", "15:00", 101.0),
    ("offpeak", "00:00", "24:00", 133.9),
]


def build_cost_inputs():
    base = load_cost_stack(DEFAULT_YAML)
    windows = [
        TOUWindowSeries(
            name=name, start_hhmm=s, end_hhmm=e, days_of_week="all",
            rate_fy=FYRateSeries(
                unit="$/MWh", escalation_rate_pct=0.0,
                by_fy_end={2026: rate, 2027: rate, 2028: rate},
            ),
        )
        for name, s, e, rate in TOU_RETAIL
    ]
    tou = EnergyPricing(mode="tou_custom", tou_windows=windows)
    return base.model_copy(update={"energy_pricing": tou})


def volumetric_price_per_kwh(idx: pd.DatetimeIndex, inp) -> pd.Series:
    """Retail energy + certificate/market adders per kWh, DLFxTLF uplifted."""
    ones = pd.Series(1.0, index=idx)
    vol = (
        energy_cost_series(ones, inp)
        + lgc_cost_series(ones, inp)
        + stc_cost_series(ones, inp)
        + ess_cost_series(ones, inp)
        + market_fees_cost_series(ones, inp)
        + renewable_product_cost_series(ones, inp)
    )
    return apply_losses(vol, inp)


def network_price_per_kwh(idx: pd.DatetimeIndex, tariff: str) -> pd.Series:
    """Per-interval network variable rate ($/kWh) under the 2026-27 price list.

    The stock dispatcher's price signal omits network TOU rates; the policy
    analysis needs them in the objective so the battery actually arbitrages
    the network tariff (value stream 2).
    """
    with network_mod.use_price_list_fy(FY_END):
        rates = network_mod.get_tariff_rates(tariff)
    band_rate = {
        "on_peak": rates.on_peak_c_per_kwh,
        "shoulder": rates.shoulder_c_per_kwh,
        "off_peak": rates.off_peak_c_per_kwh,
        "overnight": rates.overnight_c_per_kwh,
        "super_off_peak": rates.super_off_peak_c_per_kwh,
        "anytime": rates.flat_c_per_kwh,
    }
    wd = wp.WEEKDAY_TOU[tariff]
    we = wp.WEEKEND_TOU[tariff]
    lut = np.zeros((2, 24))
    for h in range(24):
        lut[0, h] = (band_rate.get(wd[h]) or 0.0) / 100.0
        lut[1, h] = (band_rate.get(we[h]) or 0.0) / 100.0
    is_we = (idx.dayofweek.values >= 5).astype(int)
    return pd.Series(lut[is_we, idx.hour.values], index=idx)


def breakdown(res) -> dict:
    return {
        "energy": float(res.energy_aud),
        "network": float(res.network_aud),
        "ircr": float(res.ircr_aud),
        "ess": float(res.ess_aud),
        "market_fees": float(res.market_fees_aud),
        "lgc": float(res.lgc_aud),
        "stc": float(res.stc_aud),
        "renewable_product": float(res.renewable_product_aud),
        "losses_uplift": float(res.losses_uplift_aud),
        "export_revenue": -float(res.export_revenue_aud),
        "total": float(res.total_aud),
    }


def day_slice(series: pd.Series, day: str) -> list[float]:
    return [round(float(v), 3) for v in series.loc[day].to_numpy()]


def run_scenario(
    name: str,
    load: pd.Series,
    solar_ac: pd.Series,
    bess_kwh: float,
    allow_grid_charge: bool,
    inp,
    site: SiteStandingData,
    baseline_tariff: str,
    vol_price: pd.Series,
    sample_days: list[str],
) -> dict:
    t0 = time.perf_counter()
    zero = pd.Series(0.0, index=load.index)

    def dispatch_and_cost(price_tariff: str):
        """Dispatch under price_tariff's network TOU signal, then re-select the
        cheapest tariff on the residual imports and cost the bill under it."""
        if bess_kwh > 0:
            cfg = BESSConfig(
                power_kw=bess_kwh / 2.0, energy_kwh=bess_kwh,
                allow_grid_charge=allow_grid_charge,
            )
            elig, lam, k = _ircr_lp_signal(load.index, inp.ircr)
            price = vol_price + network_price_per_kwh(load.index, price_tariff)
            d = dispatch_lp(
                load, solar_ac, cfg,
                marginal_price_per_kwh=price,
                ircr_price_per_kwh=lam, ircr_eligible=elig, ircr_top_k=k,
            )
            imp_, exp_ = d.grid_import_kwh, d.grid_export_kwh
            ch_, dis_, soc_ = d.charge_kwh, d.discharge_kwh, d.soc_kwh
        else:
            net = load - solar_ac
            imp_ = net.clip(lower=0.0)
            exp_ = (-net).clip(lower=0.0)
            ch_ = dis_ = soc_ = zero
        sel = select_cheapest_tariff(imp_, site, fy_end=FY_END, include_rt5_rt6=False)
        tariff_ = sel.chosen or price_tariff
        res_ = compute_cost_stack(imp_, site, inp, tariff=tariff_, export_kwh_30min=exp_)
        return imp_, exp_, ch_, dis_, soc_, tariff_, res_

    # Pass 1: dispatch under the family baseline tariff's price signal (mirrors
    # the repo's model: the customer starts on that tariff). If the residual
    # selects a different tariff — e.g. a flat baseline flips to a TOU tariff —
    # re-dispatch once under the new tariff's signal so the battery actually
    # sees the network TOU shape it will be billed on. Keep the cheaper bill.
    imp, exp, charge, discharge, soc, tariff, res = dispatch_and_cost(baseline_tariff)
    if bess_kwh > 0 and tariff != baseline_tariff:
        second = dispatch_and_cost(tariff)
        if second[6].total_aud < res.total_aud:
            imp, exp, charge, discharge, soc, tariff, res = second
    ircr_meth = res.methodology.get("ircr", {}).get("by_cap_year", {})
    cap_info = ircr_meth.get(CAP_YEAR, {})
    out = {
        "name": name,
        "bess_kwh": bess_kwh,
        "allow_grid_charge": allow_grid_charge,
        "tariff": tariff,
        "tariff_switched": tariff != baseline_tariff,
        "components": breakdown(res),
        "grid_import_mwh": float(imp.sum()) / 1000.0,
        "grid_export_mwh": float(exp.sum()) / 1000.0,
        "bess_throughput_mwh": float(discharge.sum()) / 1000.0,
        "bess_cycles": (
            float(discharge.sum()) / bess_kwh if bess_kwh > 0 else 0.0
        ),
        "ircr_median_mw": float(cap_info.get("median_mw", 0.0)),
        "ircr_capacity_mw": float(cap_info.get("capacity_mw", 0.0)),
        "ircr_annual_aud": float(cap_info.get("annual_cost_aud", 0.0)),
        "ircr_peak_intervals": cap_info.get("peak_intervals", [])[:12],
        "days": {
            day: {
                "import": day_slice(imp, day),
                "charge": day_slice(charge, day),
                "discharge": day_slice(discharge, day),
                "soc": day_slice(soc, day),
            }
            for day in sample_days
        },
        "runtime_s": round(time.perf_counter() - t0, 2),
    }
    print(
        f"    {name:10s} tariff={tariff:5s} total=${out['components']['total']:>10,.0f} "
        f"ircr=${out['components']['ircr']:>9,.0f} cycles={out['bess_cycles']:.0f} "
        f"[{out['runtime_s']:.1f}s]"
    )
    return out


def attribute(
    fam_base: dict, runs: dict, sizes: list[int], solar: bool,
    capex_per_kwh: float = CAPEX_PER_KWH,
) -> dict:
    """Value stack per BESS size, measured against the family baseline."""
    out = {}
    b = fam_base["components"]
    for k in sizes:
        key = str(k)
        if solar:
            s1, s2 = runs["S1"][key]["components"], runs["S2"][key]["components"]
            value = b["total"] - s2["total"]
            streams = {
                "ircr": b["ircr"] - s2["ircr"],
                "network": b["network"] - s2["network"],
                "solar_shift": b["energy"] - s1["energy"],
                "grid_arbitrage": s1["energy"] - s2["energy"],
            }
        else:
            b1 = runs["B1"][key]["components"]
            value = b["total"] - b1["total"]
            streams = {
                "ircr": b["ircr"] - b1["ircr"],
                "network": b["network"] - b1["network"],
                "solar_shift": 0.0,
                "grid_arbitrage": b["energy"] - b1["energy"],
            }
        streams["other"] = value - sum(streams.values())
        capex = capex_per_kwh * k
        # IRCR savings arrive IRCR_DELAY_YEARS after install: year-1 cash is
        # the non-IRCR streams only; the full stack flows from year 2 on.
        # cumulative(t) = v_non*min(t,1) + value*max(0, t-1)  (for 1-yr delay)
        v_non = value - streams["ircr"]
        if value <= 0:
            payback = None
        elif v_non >= capex:
            payback = capex / v_non
        else:
            payback = IRCR_DELAY_YEARS + (capex - v_non * IRCR_DELAY_YEARS) / value

        def gap_for(t: float) -> float:
            cum = v_non * min(t, IRCR_DELAY_YEARS) + value * max(0.0, t - IRCR_DELAY_YEARS)
            return max(0.0, capex - cum)

        gap = gap_for(PAYBACK_THRESHOLD_YEARS)
        gap2 = gap_for(SECONDARY_THRESHOLD_YEARS)
        breakeven = (
            v_non * IRCR_DELAY_YEARS
            + value * (PAYBACK_THRESHOLD_YEARS - IRCR_DELAY_YEARS)
        ) / k
        out[key] = {
            "annual_value_aud": value,
            "streams": streams,
            "capex_aud": capex,
            "payback_years": payback,
            "value_per_kwh_yr": value / k,
            "support_gap_aud": gap,
            "support_gap_per_kwh": gap / k,
            "support_gap_pct_capex": 100.0 * gap / capex,
            "support_gap_3yr_aud": gap2,
            "support_gap_3yr_per_kwh": gap2 / k,
            "breakeven_capex_per_kwh": breakeven,
        }
    return out


def check_invariants(fam: dict, sizes: list[int], ircr_max_per_mw: float) -> list[str]:
    problems = []
    tol = 5.0  # $ tolerance for LP/solver noise
    for k in sizes:
        key = str(k)
        s0 = fam["S0"]["components"]["total"]
        s1 = fam["S1"][key]["components"]["total"]
        s2 = fam["S2"][key]["components"]["total"]
        b0 = fam["B0"]["components"]["total"]
        b1 = fam["B1"][key]["components"]["total"]
        if s1 > s0 + tol:
            problems.append(f"S1({key}) bill ${s1:,.0f} exceeds S0 ${s0:,.0f}")
        if s2 > s1 + tol:
            problems.append(f"S2({key}) bill ${s2:,.0f} exceeds S1 ${s1:,.0f}")
        if b1 > b0 + tol:
            problems.append(f"B1({key}) bill ${b1:,.0f} exceeds B0 ${b0:,.0f}")
        ircr_delta = fam["B0"]["components"]["ircr"] - fam["B1"][key]["components"]["ircr"]
        theo_max = (k / 2.0) / 1000.0 * ircr_max_per_mw
        if ircr_delta > theo_max * 1.01:
            problems.append(
                f"B1({key}) IRCR saving ${ircr_delta:,.0f} exceeds theoretical "
                f"max ${theo_max:,.0f}"
            )
        for run in (fam["B1"][key], fam["S1"][key], fam["S2"][key]):
            c = run["components"]
            recon = (
                c["energy"] + c["lgc"] + c["stc"] + c["ess"] + c["market_fees"]
                + c["renewable_product"] + c["ircr"] + c["network"]
                + c["export_revenue"]
            )
            if abs(recon - c["total"]) > 1.0:
                problems.append(f"{run['name']}({key}) components off by ${recon - c['total']:,.2f}")
    return problems


def pick_sample_days(load: pd.Series) -> list[str]:
    idx = load.index
    hot_mask = (
        (idx.dayofweek < 5)
        & ((idx.month == 12) | (idx.month <= 3))
        & (idx.hour >= 17) & (idx.hour < 19)
    )
    hot = load[hot_mask]
    hot_day = str(hot.idxmax().date()) if len(hot) else str(idx[0].date())
    return [hot_day, "2026-10-14"]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--smoke", action="store_true", help="manufacturing x 400 kWh only")
    ap.add_argument("--out", default=str(OUT_PATH))
    ap.add_argument("--capex", type=float, default=CAPEX_PER_KWH, help="BESS $/kWh installed")
    ap.add_argument(
        "--reattribute", metavar="RESULTS_JSON",
        help="skip the scenario runs: recompute attribution/paybacks from an "
        "existing results file (capex is arithmetic-only) and write to --out",
    )
    args = ap.parse_args()

    if args.reattribute:
        results = json.loads(Path(args.reattribute).read_text(encoding="utf-8"))
        sizes = [int(k) for k in results["meta"]["bess_sizes_kwh"]]
        results["meta"]["capex_per_kwh"] = args.capex
        results["meta"]["payback_threshold_years"] = PAYBACK_THRESHOLD_YEARS
        results["meta"]["secondary_threshold_years"] = SECONDARY_THRESHOLD_YEARS
        results["meta"]["ircr_delay_years"] = IRCR_DELAY_YEARS
        for fam in results["loads"].values():
            fam["attribution"] = {
                "no_solar": attribute(fam["B0"], fam, sizes, solar=False,
                                      capex_per_kwh=args.capex),
                "solar": attribute(fam["S0"], fam, sizes, solar=True,
                                   capex_per_kwh=args.capex),
            }
        Path(args.out).write_text(json.dumps(results, indent=1), encoding="utf-8")
        print(f"re-attributed at ${args.capex:,.0f}/kWh -> {args.out}")
        return

    loads = ["manufacturing"] if args.smoke else ["flat", "logistics", "manufacturing"]
    sizes = [REF_SIZE] if args.smoke else BESS_SIZES

    inp = build_cost_inputs()
    site = SiteStandingData(tni="WMUR", voltage="LV", assumed_power_factor=0.9)

    tdl = resolve_rate(inp.ircr.tdl_ratio_cap, CAP_YEAR)
    total_ratio = resolve_rate(inp.ircr.total_ratio_cap, CAP_YEAR)
    rcp = resolve_rate(inp.ircr.rcp_dollars_per_mw_year_cap, CAP_YEAR)
    srcc = resolve_rate(inp.ircr.srcc_pct_cap, CAP_YEAR)
    ircr_max_per_mw = tdl * total_ratio * (1.0 + srcc / 100.0) * rcp

    results = {
        "meta": {
            "generated_at": pd.Timestamp.now().isoformat(timespec="seconds"),
            "fy_end": FY_END,
            "price_list": "2026-27",
            "capex_per_kwh": args.capex,
            "bess_sizes_kwh": sizes,
            "duration_hours": 2.0,
            "solar_dc_kw": SOLAR_DC_KW,
            "solar_inverter_kw": SOLAR_INV_KW,
            "payback_threshold_years": PAYBACK_THRESHOLD_YEARS,
            "secondary_threshold_years": SECONDARY_THRESHOLD_YEARS,
            "ircr_delay_years": IRCR_DELAY_YEARS,
            "tou_retail": [
                {"name": n, "start": s, "end": e, "rate_per_mwh": r}
                for n, s, e, r in TOU_RETAIL
            ],
            "ircr": {
                "cap_year": CAP_YEAR, "tdl": tdl, "total_ratio": total_ratio,
                "rcp_per_mw_yr": rcp, "srcc_pct": srcc,
                "effective_per_mw_yr": ircr_max_per_mw,
                "window": "17:00-19:00 weekdays Dec-Mar", "top_n": 12,
            },
            "bess": {
                "rte_round_trip": 0.92, "soc_min": 0.10, "soc_max": 0.90,
                "usable_fraction": 0.80,
            },
        },
        "loads": {},
    }

    for lname in loads:
        print(f"\n== {lname} ==")
        df = pd.read_csv(DATA_DIR / f"{lname}_load.csv", parse_dates=["Interval_Start"])
        load = df.set_index("Interval_Start")["kWh"]
        sample_days = pick_sample_days(load)

        profile = helioscope_profile(0, target_index=load.index)
        solar_cfg = SolarConfig(
            dc_kw=SOLAR_DC_KW, inverter_kw=SOLAR_INV_KW, profile_source="user_csv",
        )
        solar_ac = year_ac_output(profile, solar_cfg, year_index=0).reindex(
            load.index, fill_value=0.0
        )
        zero_solar = pd.Series(0.0, index=load.index)

        # Family baselines pick their own cheapest tariff.
        b0_tariff = select_cheapest_tariff(
            load, site, fy_end=FY_END, include_rt5_rt6=False
        ).chosen
        s0_import = (load - solar_ac).clip(lower=0.0)
        s0_tariff = select_cheapest_tariff(
            s0_import, site, fy_end=FY_END, include_rt5_rt6=False
        ).chosen

        vol_price = volumetric_price_per_kwh(load.index, inp)

        # Solar family dispatches on the net position: residual load served
        # from the grid, and the true solar *surplus* available for charging.
        # With charge <= solar the LP could otherwise "charge from solar" that
        # was serving load (backfilling from the grid) — de facto grid
        # arbitrage — which would overstate the surplus-solar-shifting stream.
        residual = (load - solar_ac).clip(lower=0.0)
        surplus = (solar_ac - load).clip(lower=0.0)

        fam: dict = {
            "stats": {
                "annual_mwh": float(load.sum()) / 1000.0,
                "peak_kw": float(load.max()) * 2.0,
                "load_factor": float(load.sum()) / (float(load.max()) * 2.0 * 8760.0),
                "hot_window_mean_kw": float(
                    load[
                        (load.index.dayofweek < 5)
                        & ((load.index.month == 12) | (load.index.month <= 3))
                        & (load.index.hour >= 17) & (load.index.hour < 19)
                    ].mean()
                ) * 2.0,
                "solar_annual_mwh": float(solar_ac.sum()) / 1000.0,
                "solar_surplus_mwh": float((solar_ac - load).clip(lower=0.0).sum()) / 1000.0,
                "sample_days": sample_days,
                "day_load": {d: day_slice(load, d) for d in sample_days},
                "day_solar": {d: day_slice(solar_ac, d) for d in sample_days},
            },
            "baseline_tariff_no_solar": b0_tariff,
            "baseline_tariff_solar": s0_tariff,
        }
        fam["B0"] = run_scenario(
            "B0", load, zero_solar, 0, False, inp, site, b0_tariff, vol_price, sample_days
        )
        fam["S0"] = run_scenario(
            "S0", residual, surplus, 0, False, inp, site, s0_tariff, vol_price, sample_days
        )
        fam["B1"], fam["S1"], fam["S2"] = {}, {}, {}
        for k in sizes:
            fam["B1"][str(k)] = run_scenario(
                "B1", load, zero_solar, k, True, inp, site, b0_tariff, vol_price, sample_days
            )
            fam["S1"][str(k)] = run_scenario(
                "S1", residual, surplus, k, False, inp, site, s0_tariff, vol_price, sample_days
            )
            fam["S2"][str(k)] = run_scenario(
                "S2", residual, surplus, k, True, inp, site, s0_tariff, vol_price, sample_days
            )

        fam["attribution"] = {
            "no_solar": attribute(fam["B0"], fam, sizes, solar=False,
                                  capex_per_kwh=args.capex),
            "solar": attribute(fam["S0"], fam, sizes, solar=True,
                               capex_per_kwh=args.capex),
        }
        problems = check_invariants(fam, sizes, ircr_max_per_mw)
        fam["invariant_problems"] = problems
        for p in problems:
            print(f"  !! INVARIANT: {p}")
        results["loads"][lname] = fam

    Path(args.out).write_text(json.dumps(results, indent=1), encoding="utf-8")
    print(f"\nwrote {args.out}")

    # Headline table
    print(f"\n{'load':14s} {'kWh':>5s} {'value$/yr':>10s} {'payback':>8s} {'ircr%':>6s}")
    for lname, fam in results["loads"].items():
        for k in sizes:
            a = fam["attribution"]["solar"][str(k)]
            pb = f"{a['payback_years']:.1f}y" if a["payback_years"] else "never"
            ircr_pct = (
                100.0 * a["streams"]["ircr"] / a["annual_value_aud"]
                if a["annual_value_aud"] > 0 else 0.0
            )
            print(f"{lname:14s} {k:>5d} {a['annual_value_aud']:>10,.0f} {pb:>8s} {ircr_pct:>5.0f}%")


if __name__ == "__main__":
    main()
