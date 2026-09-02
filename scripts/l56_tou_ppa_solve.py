"""Solve the evening-block price of a time-of-use solar PPA for an equity-IRR target.

The developer overlay prices renewable energy at a single $/kWh. This asks the
question one level up: given a PPA whose price varies by time of day, with two
blocks already fixed by negotiation, what does the third block have to be for
the expansion to clear a given equity IRR?

The trick that makes it fall out of the existing machinery is that
``_build_price_point`` computes revenue as ``ppa_price * (1+esc)^y * volume[y]``.
Passing ``ppa_price=1.0`` and a *revenue* series in place of the volume series
therefore yields exactly the time-of-use revenue, CPI-escalated on price, with
every other mechanic -- debt, dev fee, AMC, rooftop rent, opex -- untouched.

Only the **incremental** case is priced: the existing array and battery are
sunk, so capex, opex and the battery replacement all cancel against the
delta=0 reference, exactly as ``l56_pv_developer.py`` does it.

Band volumes are measured on year 1 and their *shares* held constant across the
term. Degradation is a uniform derate on solar output, so the intra-day shape
of renewable delivery barely moves; the battery's shifting contribution is a
second-order effect on the split.

    python scripts/l56_tou_ppa_solve.py --results <run>/results.json \\
        --load <run>/l56_portfolio_load.csv --yaml <stack>.yaml \\
        --target-irr 15 --band 09:00-15:00=0.22 --band 15:00-21:00=solve \\
        --band default=0.29 --out <run>/tou_ppa.json
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.api import load_profile  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig, FinanceConfig, SiteStandingData, SolarConfig,
)
from wem_solar_bess_optimiser.optimiser import developer as D  # noqa: E402
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402


def _load_sibling(name: str, filename: str):
    """Import a sibling script as a module, to reuse its helpers rather than
    re-derive the incremental-rent and shim logic that already lives there."""
    spec = importlib.util.spec_from_file_location(name, REPO / "scripts" / filename)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def band_mask(idx: pd.DatetimeIndex, start_hhmm: str, end_hhmm: str) -> np.ndarray:
    """All-days time-of-day mask, half-open [start, end). Wraps past midnight."""
    sh, sm = (int(v) for v in start_hhmm.split(":"))
    eh, em = (int(v) for v in end_hhmm.split(":"))
    start, end = sh * 60 + sm, eh * 60 + em
    mod = idx.hour.values * 60 + idx.minute.values
    return (mod >= start) & (mod < end) if start <= end else (mod >= start) | (mod < end)


def interval_renewable(load: pd.Series, kwp: float, meta: dict, site, cost_inputs,
                       tariff: str) -> pd.Series:
    """Renewable energy delivered to load, per interval, for one array size.

    ``load - grid_import`` is the quantity the PPA bills against: everything the
    site consumed that did not come across the meter, whether it arrived
    straight from the panels or via the battery.
    """
    prof = helioscope_profile(int(meta["azimuth"]), target_index=load.index)
    solar = SolarConfig(dc_kw=kwp, inverter_kw=kwp / meta["dc_ac_ratio"],
                        profile_source="user_csv", coupling="AC")
    bess = BESSConfig(energy_kwh=meta["existing_bess_kwh"],
                      power_kw=meta["existing_bess_kw"])
    y1 = evaluate_year1(solar, bess, load, prof, site, cost_inputs, tariff=tariff,
                        dispatch="lp", pf=0.9, auto_pick_scenario_tariff=False)
    return (load - y1.grid_import_kwh).clip(lower=0.0)


def solve_x(target_irr_pct: float, *, shares: dict, fixed: dict, ren_by_year: list,
            shim, dev, finance, project_start, debt_sched, rent_by_year,
            lo: float = 0.0, hi: float = 5.0, tol: float = 1e-7) -> tuple:
    """Bisect the solved band's price against the equity-IRR target.

    Equity IRR rises monotonically with the price, so a plain bisection is
    safe. Returns ``(price, irr_at_price)``; price is None when the target is
    unreachable inside the bracket.
    """
    def irr_at(x: float):
        # Revenue per year at base-date prices; ppa_price=1.0 turns
        # _build_price_point's volume argument into a revenue argument.
        blend = fixed["low"] * shares["low"] + x * shares["mid"] + fixed["high"] * shares["high"]
        rev = [blend * v for v in ren_by_year]
        pp = D._build_price_point(
            1.0, cfg=shim, dev=dev, finance=finance, project_start=project_start,
            debt_sched=debt_sched, replacements={}, renewable_kwh_by_year=rev,
            rooftop_rent_by_year=rent_by_year)
        return pp.equity_irr_pct, pp, blend

    lo_irr, _, _ = irr_at(lo)
    hi_irr, _, _ = irr_at(hi)
    if hi_irr is None or hi_irr < target_irr_pct:
        return None, None, None, None
    for _ in range(200):
        mid = 0.5 * (lo + hi)
        m_irr, pp, blend = irr_at(mid)
        if m_irr is not None and m_irr >= target_irr_pct:
            hi = mid
        else:
            lo = mid
        if hi - lo < tol:
            break
    price = 0.5 * (lo + hi)
    irr_final, pp, blend = irr_at(price)
    return price, irr_final, pp, blend


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, required=True,
                    help="results.json from l56_pv_increment.py")
    ap.add_argument("--load", type=Path, required=True)
    ap.add_argument("--yaml", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--delta-kw", type=float, default=380.0,
                    help="the expansion being priced")
    ap.add_argument("--target-irr", type=float, default=15.0)
    ap.add_argument("--term", type=int, default=20)
    ap.add_argument("--rental-scale", type=Path,
                    default=REPO / "scripts" / "l56_rental_scale.json")
    ap.add_argument("--rent-ratchet", action="store_true")
    ap.add_argument("--low-window", default="09:00-15:00")
    ap.add_argument("--low-price", type=float, default=0.22)
    ap.add_argument("--mid-window", default="15:00-21:00")
    ap.add_argument("--high-price", type=float, default=0.29,
                    help="price outside both windows")
    a = ap.parse_args(argv)

    inc_mod = _load_sibling("l56_pv_increment", "l56_pv_increment.py")
    dev_mod = _load_sibling("l56_pv_developer", "l56_pv_developer.py")
    # Same tiered-demand fallback the sizing run used, so the year-1 dispatch
    # here reproduces the one behind results.json rather than a cheaper variant.
    inc_mod.enable_tiered_future_pricing()

    res = json.loads(a.results.read_text(encoding="utf-8"))
    meta = res["meta"]
    cells = {float(c["delta_kw"]): c for c in res["cells"]}
    ref, cell = cells[0.0], cells[a.delta_kw]

    cost_inputs = load_cost_stack(a.yaml)
    scale, scale_src = dev_mod.load_scale(a.rental_scale)
    dev = cost_inputs.developer.model_copy(update={
        "rooftop_rental_scale_by_absorption_pct": scale,
        "min_equity_irr_pct": a.target_irr,
    })
    finance = FinanceConfig(project_life_years=a.term, capex_bess_per_kwh=0.0)
    project_start = pd.Timestamp(meta["project_start"])
    site = SiteStandingData(tni="WMUR", voltage="LV", assumed_power_factor=0.9)

    # ---- year-1 band split of the *incremental* renewable energy ----------
    load = load_profile(a.load)
    if meta.get("shift_days"):
        load = load.set_axis(load.index + pd.Timedelta(days=int(meta["shift_days"])))
    tariff = cell["tariff_scenario"]
    ren_big = interval_renewable(load, cell["total_kwp"], meta, site, cost_inputs, tariff)
    ren_small = interval_renewable(load, ref["total_kwp"], meta, site,
                                   cost_inputs, ref["tariff_scenario"])
    ren_inc_iv = (ren_big - ren_small).clip(lower=0.0)

    lo_s, lo_e = a.low_window.split("-")
    mid_s, mid_e = a.mid_window.split("-")
    m_low = band_mask(ren_inc_iv.index, lo_s, lo_e)
    m_mid = band_mask(ren_inc_iv.index, mid_s, mid_e)
    if (m_low & m_mid).any():
        raise SystemExit("the two priced windows overlap")
    m_high = ~(m_low | m_mid)
    band_kwh = {"low": float(ren_inc_iv[m_low].sum()),
                "mid": float(ren_inc_iv[m_mid].sum()),
                "high": float(ren_inc_iv[m_high].sum())}
    total_y1 = sum(band_kwh.values())
    shares = {k: (v / total_y1 if total_y1 else 0.0) for k, v in band_kwh.items()}

    # ---- incremental cashflow scaffolding, per l56_pv_developer ----------
    capex_inc = cell["capex_aud"] - ref["capex_aud"]
    opex_inc = [c - r for c, r in
                zip(cell["opex_by_year"], ref["opex_by_year"])][:a.term]
    ren_cell = dev_mod.renewable_by_year(cell, a.term)
    ren_ref = dev_mod.renewable_by_year(ref, a.term)
    ren_inc = [c - r for c, r in zip(ren_cell, ren_ref)]
    rent = dev_mod.incremental_rent(scale, cell, ref, ratchet=a.rent_ratchet)
    esc = dev.rooftop_rental_escalation_pct / 100.0
    rent_by_year = [rent["delta_rent_year1_aud"] * (1.0 + esc) ** y
                    for y in range(a.term)]
    debt_sched = D._amortising_debt_schedule(
        capex_inc * dev.ltc_pct / 100.0, dev.debt_rate_pct,
        dev.debt_tenor_years, a.term)
    shim = dev_mod._Shim(capex_inc, opex_inc, cell["baseline_cost_year1"],
                         cell["with_system_cost_year1"],
                         cell["with_system_breakdown"].get("renewable_product", 0.0))

    # The replay's year-1 renewable and the dispatch re-run here should agree;
    # a gap means the two are not describing the same system.
    drift = abs(total_y1 - ren_inc[0]) / max(ren_inc[0], 1.0)
    if drift > 0.02:
        raise SystemExit("band split (%.0f kWh) and replay year 1 (%.0f kWh) "
                         "disagree by %.1f%%" % (total_y1, ren_inc[0], 100 * drift))

    fixed = {"low": a.low_price, "high": a.high_price}
    x, irr_final, pp, blend = solve_x(
        a.target_irr, shares=shares, fixed=fixed, ren_by_year=ren_inc,
        shim=shim, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, rent_by_year=rent_by_year)

    # Flat-price comparator: what a single price would have to be for the same
    # hurdle, so the time-of-use structure can be read against a plain PPA.
    flat = D._ppa_min_for_irr_target(
        a.target_irr, cfg=shim, dev=dev, finance=finance,
        project_start=project_start, debt_sched=debt_sched, replacements={},
        renewable_kwh_by_year=ren_inc, rooftop_rent_by_year=rent_by_year)

    # Customer ceiling: the incremental grid-bill saving the expansion delivers
    # is the most the customer can pay before it stops being worth doing.
    d_sav = cell["savings_year1"] - ref["savings_year1"]
    ceiling = D._ppa_max_for_customer_savings(d_sav, ren_inc[0])

    out = {
        "inputs": {
            "results": str(a.results), "yaml": str(a.yaml),
            "delta_kw": a.delta_kw, "target_equity_irr_pct": a.target_irr,
            "term_years": a.term, "project_start": str(project_start),
            "price_base_date": "operation start (base factor 1.0)",
            "bands": {"low": {"window": a.low_window, "price": a.low_price},
                      "mid": {"window": a.mid_window, "price": "solved"},
                      "high": {"window": "all other hours", "price": a.high_price}},
            "rental_scale_source": scale_src,
            "ppa_escalation_pct": dev.ppa_escalation_pct,
            "ltc_pct": dev.ltc_pct, "debt_rate_pct": dev.debt_rate_pct,
            "debt_tenor_years": dev.debt_tenor_years,
            "dev_fee_pct_of_capex": dev.dev_fee_pct_of_capex,
            "amc_pct_of_capex_per_year": dev.amc_pct_of_capex_per_year,
        },
        "expansion": {
            "capex_inc_aud": capex_inc, "capex_per_kw": capex_inc / a.delta_kw,
            "equity_aud": pp.equity_aud if pp else None,
            "debt_aud": pp.debt_aud if pp else None,
            "dev_fee_aud": pp.dev_fee_aud if pp else None,
            "rooftop_rent_year1_aud": rent["delta_rent_year1_aud"],
            "renewable_inc_year1_kwh": ren_inc[0],
            "renewable_inc_by_year_kwh": ren_inc,
        },
        "band_split_year1": {
            "kwh": band_kwh, "shares_pct": {k: 100 * v for k, v in shares.items()},
            "total_kwh": total_y1,
        },
        "solution": {
            "solved_mid_price_per_kwh": x,
            "solved_mid_price_c_per_kwh": None if x is None else 100 * x,
            "equity_irr_pct_at_solution": irr_final,
            "volume_weighted_price_per_kwh": blend,
            "flat_price_for_same_hurdle_per_kwh": flat,
            "customer_ceiling_per_kwh": ceiling,
            "headroom_c_per_kwh": (None if (blend is None or ceiling is None)
                                   else 100 * (ceiling - blend)),
            "ppa_revenue_year1_aud": None if blend is None else blend * ren_inc[0],
        },
    }
    if pp is not None:
        out["solution"]["equity_cashflows"] = list(pp.equity_cashflows)
        out["solution"]["investor_project_irr_pct"] = pp.investor_project_irr_pct
        out["solution"]["year1_equity_yield_pct"] = pp.year1_equity_yield_pct
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(out, indent=2), encoding="utf-8")

    c = lambda v: "n/a" if v is None else "%.2f" % (100 * v)
    print("=" * 78)
    print("TOU PPA solve — +%.0f kWp expansion, %.0f%% equity IRR target"
          % (a.delta_kw, a.target_irr))
    print("=" * 78)
    print("incremental capex   $%s  (equity $%s, debt $%s, dev fee $%s)"
          % (format(capex_inc, ",.0f"), format(pp.equity_aud, ",.0f"),
             format(pp.debt_aud, ",.0f"), format(pp.dev_fee_aud, ",.0f")))
    print("incremental rooftop rent year 1  $%s" % format(rent["delta_rent_year1_aud"], ",.0f"))
    print("incremental renewable year 1     %s kWh" % format(ren_inc[0], ",.0f"))
    print()
    print("year-1 band split of that energy")
    for key, label in (("low", "%s @ %sc" % (a.low_window, c(a.low_price))),
                       ("mid", "%s @ solved" % a.mid_window),
                       ("high", "all other hours @ %sc" % c(a.high_price))):
        print("  %-28s %10s kWh  %5.1f%%"
              % (label, format(band_kwh[key], ",.0f"), 100 * shares[key]))
    print()
    print("SOLVED evening price          %s c/kWh" % c(x))
    print("  equity IRR at that price    %.2f%%" % irr_final)
    print("  volume-weighted PPA         %s c/kWh" % c(blend))
    print("  flat PPA for same hurdle    %s c/kWh" % c(flat))
    print("  customer ceiling            %s c/kWh   headroom %s c/kWh"
          % (c(ceiling), "n/a" if ceiling is None else "%.2f" % (100 * (ceiling - blend))))
    print()
    print("wrote %s" % a.out)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
