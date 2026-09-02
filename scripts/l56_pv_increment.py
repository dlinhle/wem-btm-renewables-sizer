"""Incremental-PV study for a site that already has PV and a BESS installed.

The question this answers is *not* "what system should this site build" — it is
"the site already has X kWp and Y kWh; is another Z kWp worth it".

That distinction drives the whole design, because the sweep CLI cannot express
it. Three problems:

- ``wem-sizer size`` measures every cell's NPV against a *no-system* baseline,
  so a site with sunk plant sees every number inflated by the plant it already
  owns.
- ``sweep.py:_evaluate_cell`` builds ``BESSConfig(power_kw, energy_kwh,
  coupling)`` with no ``augmentation_*`` fields, so a sunk battery cannot carry
  a replacement cost.
- ``api.run_sizing_sweep`` plumbs only three keys into ``FinanceConfig``, so
  battery capex cannot be zeroed for a battery that is already paid for.

So we drive ``evaluate_year1`` + ``project_life_replay`` directly, the same way
``scripts/policy_paper/run_scenarios.py`` does.

**The differencing trick.** Every cell is evaluated with the *gross* site load
and a ``SolarConfig`` for the *total* array (existing + increment). The
no-system baseline is therefore identical across cells, so subtracting the
delta=0 cashflow stream from cell delta cancels the sunk plant exactly — in
capex ($/kW x (E+d) - $/kW x E = $/kW x d), in opex, and in the degradation
replay. What survives is the true incremental case for the added kWp. The
battery's replacement outflow is identical in every cell and cancels too; it is
reported in the total-cost view rather than the incremental one.

Usage::

    python scripts/l56_pv_increment.py --load inputs/L56_makers_load.csv \
        --existing-kwp 465 --existing-bess-kwh 450 \
        --increment-max 400 --increment-step 50 --out <dir>/results.json
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.api import (  # noqa: E402
    DEFAULT_COST_STACK_YAML, load_profile,
)
from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.tariff_selection import (  # noqa: E402
    select_cheapest_tariff,
)
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig, FinanceConfig, SiteStandingData, SolarConfig,
)
from wem_solar_bess_optimiser.optimiser.finance import irr, npv, payback_years  # noqa: E402
from wem_solar_bess_optimiser.optimiser.replay import project_life_replay  # noqa: E402
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402
from wem_solar_bess_optimiser.utils.intervals import resolve_rate  # noqa: E402

# Mirrors OptimiserConfig.dc_ac_ratio / bess_c_rate so existing plant is sized
# on the same conventions the sweep would use for new plant.
DC_AC_RATIO = 1.3
BESS_C_RATE = 0.5
# sweep.py clamps zero configs to this to dodge divide-by-zero downstream.
ZERO_CLAMP = 0.0001


def enable_tiered_future_pricing(esc_pct: float = 2.5) -> int:
    """Make ``network_annual_cost`` price future FYs instead of raising.

    ``stack.py`` costs network one financial year at a time and, for any FY
    with no vendored price list, drops into an ``except FileNotFoundError``
    branch (``stack.py:361-405``) that re-prices the year inline. That inline
    path charges ``monthly_max_kva x demand_c_per_kva_day x days`` against the
    **whole** peak, whereas the real ``network_annual_cost`` charges only the
    excess above the tier floor (``network.py:512-518``:
    ``excess = max(0, peak - tier.lower_kva)``).

    For a tiered demand tariff like RT6 at ~690 kVA that is a multiple-fold
    over-charge, and it lands from project year 2 onward because only two FYs
    are vendored against a 20-year horizon. Measured on this site it inflates
    RT6 network cost by +23.6% in year 2 and +18.6% in year 3, then escalation
    resumes normally — while a demand-free tariff like RT34 is untouched. That
    asymmetry corrupts any comparison between a demand tariff and a flat one.

    Rather than patch shared engine code mid-study, we make the *primary* path
    succeed: ``get_tariff_rates`` and ``get_tariff_tiers`` fall back to the
    latest vendored FY with uniform escalation applied, so the
    ``FileNotFoundError`` never fires and the full tier logic runs every year.
    Returns the latest vendored FY end.
    """
    from wem_solar_bess_optimiser import ACTIVE_FY_PRICE_LIST
    from wem_solar_bess_optimiser.cost_stack import network as nm

    latest_fy = int(ACTIVE_FY_PRICE_LIST.split("-")[0]) + 1
    raw_rates, raw_tiers = nm.get_tariff_rates, nm.get_tariff_tiers

    def _years_beyond(fy) -> int:
        # network_annual_cost calls get_tariff_rates(tariff) with no fy, relying
        # on the thread-local active FY that use_price_list_fy sets, so resolve
        # that when the argument is absent — otherwise escalation is silently 0.
        target = fy or nm._current_fy()
        try:
            end = int(str(target).split("-")[0]) + 1
        except (ValueError, AttributeError, IndexError):
            return 0
        return max(0, end - latest_fy)

    def rates(tariff, fy=None):
        try:
            return raw_rates(tariff, fy)
        except FileNotFoundError:
            with nm.use_price_list_fy(latest_fy):
                base = raw_rates(tariff)
            return nm.fallback_escalate_rates(base, _years_beyond(fy), esc_pct)

    def tiers(tariff, fy=None):
        try:
            return raw_tiers(tariff, fy)
        except FileNotFoundError:
            with nm.use_price_list_fy(latest_fy):
                base = raw_tiers(tariff)
            f = (1 + esc_pct / 100.0) ** _years_beyond(fy)
            return [
                nm.DemandTier(
                    lower_kva=t.lower_kva, upper_kva=t.upper_kva,
                    fixed_c_per_day=(t.fixed_c_per_day or 0.0) * f,
                    demand_c_per_kva_day=(t.demand_c_per_kva_day or 0.0) * f,
                    raw_band_label=t.raw_band_label,
                )
                for t in base
            ]

    nm.get_tariff_rates, nm.get_tariff_tiers = rates, tiers
    return latest_fy


def _bess_config(energy_kwh: float, aug_year, aug_capex_per_kwh: float) -> BESSConfig:
    return BESSConfig(
        energy_kwh=max(energy_kwh, ZERO_CLAMP),
        power_kw=max(energy_kwh * BESS_C_RATE, ZERO_CLAMP),
        augmentation_year=aug_year,
        augmentation_capex_per_kwh=aug_capex_per_kwh,
    )


def _solar_config(dc_kw: float) -> SolarConfig:
    dc = max(dc_kw, ZERO_CLAMP)
    return SolarConfig(
        dc_kw=dc, inverter_kw=max(dc / DC_AC_RATIO, ZERO_CLAMP),
        profile_source="user_csv", coupling="AC",
    )


def _breakdown(res) -> dict:
    """Mirror of year1._breakdown so a re-costed stack patches in cleanly."""
    return {
        "energy": float(res.energy_aud), "network": float(res.network_aud),
        "ircr": float(res.ircr_aud), "ess": float(res.ess_aud),
        "market_fees": float(res.market_fees_aud), "lgc": float(res.lgc_aud),
        "stc": float(res.stc_aud),
        "renewable_product": float(res.renewable_product_aud),
        "losses_uplift": float(res.losses_uplift_aud),
        "export_revenue": -float(res.export_revenue_aud),
        "total": float(res.total_aud),
    }


def repick_tariff_on_full_stack(y1, site, cost_inputs, fy_end, include_rt5_rt6):
    """Re-select the scenario tariff by pricing the residual under the *full*
    cost stack, not network cost alone.

    ``evaluate_year1``'s built-in ``auto_pick_scenario_tariff`` delegates to
    ``select_cheapest_tariff``, which ranks candidates on
    ``network_annual_cost``. But the savings it then reports come from
    ``compute_cost_stack``, and the two do not agree: the stack prices network
    **per financial year** (``stack.py:339``) and falls back to escalated rates
    for any FY whose price list is not vendored. That fallback
    (``stack.py:390-401``) charges ``max_kva x demand_rate x days`` with no
    demand tiering, so tiered demand tariffs come out far dearer under the
    stack than under the selector.

    Ranking on the same model that reports the dollars is the only
    self-consistent choice, so we price every eligible candidate with
    ``compute_cost_stack`` and take the winner. Returns
    ``(patched_y1, ranking)``.
    """
    gi = y1.grid_import_kwh
    if float(gi.sum()) <= 1.0:
        return y1, []
    sel = select_cheapest_tariff(gi, site, fy_end=fy_end,
                                 include_rt5_rt6=include_rt5_rt6)
    ranking = []
    best_code, best_res = None, None
    for cand in sel.candidates:
        if not cand.eligible:
            continue
        try:
            res = compute_cost_stack(gi, site, cost_inputs, tariff=cand.code,
                                     export_kwh_30min=y1.grid_export_kwh)
        except Exception:  # noqa: BLE001 — an unpriceable candidate is not fatal
            continue
        ranking.append({
            "code": cand.code,
            "selector_network_aud": cand.annual_aud,
            "stack_network_aud": float(res.network_aud),
            "stack_total_aud": float(res.total_aud),
        })
        if best_res is None or res.total_aud < best_res.total_aud:
            best_code, best_res = cand.code, res
    ranking.sort(key=lambda r: r["stack_total_aud"])
    if best_code is None or best_code == y1.tariff:
        return y1, ranking
    # Patch every field evaluate_year1 derived from the with-system stack.
    y1.tariff = best_code
    y1.with_system_cost_year1 = float(best_res.total_aud)
    y1.savings_year1 = float(y1.baseline_cost_year1 - best_res.total_aud)
    y1.network_cost_year1 = float(best_res.network_aud)
    y1.energy_cost_year1 = float(best_res.energy_aud)
    y1.lgc_cost_year1 = float(best_res.lgc_aud)
    y1.stc_cost_year1 = float(best_res.stc_aud)
    y1.ircr_cost_year1 = float(best_res.ircr_aud)
    y1.ess_cost_year1 = float(best_res.ess_aud)
    y1.market_fees_cost_year1 = float(best_res.market_fees_aud)
    y1.renewable_product_cost_year1 = float(best_res.renewable_product_aud)
    y1.losses_uplift_year1 = float(best_res.losses_uplift_aud)
    y1.with_system_breakdown = _breakdown(best_res)
    by_cap = best_res.methodology.get("ircr", {}).get("by_cap_year", {})
    if by_cap:
        caps = [i["median_mw"] * i["tdl"] * i["total"] * (1.0 + i["srcc_pct"] / 100.0)
                for i in by_cap.values()]
        y1.ircr_capacity_mw = float(sum(caps) / len(caps))
    return y1, ranking


def evaluate_cell(delta_kw, load, profile, site, cost_inputs, finance, tariff,
                  existing_kwp, bess_kwh, aug_year, aug_capex, project_start,
                  per_cell_tariff, fy_end, include_rt5_rt6) -> dict:
    """Evaluate one increment against the gross load with the total array."""
    t0 = time.perf_counter()
    total_kwp = existing_kwp + delta_kw
    solar_cfg = _solar_config(total_kwp)
    bess_cfg = _bess_config(bess_kwh, aug_year, aug_capex)

    y1 = evaluate_year1(
        solar_cfg, bess_cfg, load, profile, site, cost_inputs,
        tariff=tariff, dispatch="lp", config_id="delta%d" % int(delta_kw),
        pf=site.assumed_power_factor,
        auto_pick_scenario_tariff=False,
    )
    tariff_ranking = []
    if per_cell_tariff:
        y1, tariff_ranking = repick_tariff_on_full_stack(
            y1, site, cost_inputs, fy_end, include_rt5_rt6
        )
    plr = project_life_replay(
        y1, site, cost_inputs, finance, tariff=y1.tariff,
        project_start=project_start, baseline_tariff=tariff,
    )

    # How much of the battery's charging came from genuine PV surplus rather
    # than midday grid backfill. dispatch_lp constrains charge <= solar_ac,
    # which permits charging from solar that was already serving load (the grid
    # then backfills the load) — de facto grid arbitrage. Quantify it rather
    # than assume it away; run_scenarios.py:465 flags the same behaviour.
    surplus = (y1.solar_ac_kwh - load).clip(lower=0.0)
    charge = y1.bess_charge_kwh
    charge_total = float(charge.sum())
    charge_from_surplus = float(pd.concat([charge, surplus], axis=1).min(axis=1).sum())

    peak_kva = (float(max(y1.monthly_peak_kva_with_system.values()))
                if y1.monthly_peak_kva_with_system else 0.0)

    return {
        "delta_kw": float(delta_kw),
        "total_kwp": float(total_kwp),
        "tariff_scenario": y1.tariff,
        "tariff_ranking": tariff_ranking,
        "capex_aud": float(plr.capex_aud),
        "capex_breakdown": {k: float(v) for k, v in plr.capex_breakdown.items()},
        "cashflows": [float(x) for x in plr.cashflows],
        "savings_by_year": [float(x) for x in plr.savings_by_year],
        "opex_by_year": [float(x) for x in plr.opex_by_year],
        "npv_vs_nosystem": float(plr.npv_aud),
        "irr_vs_nosystem": None if plr.irr is None else float(plr.irr),
        "baseline_cost_year1": float(y1.baseline_cost_year1),
        "with_system_cost_year1": float(y1.with_system_cost_year1),
        "savings_year1": float(y1.savings_year1),
        "solar_generation_mwh": float(y1.annual_solar_generation_kwh) / 1000.0,
        # Direct solar->load only; excludes battery-routed energy. Kept for
        # continuity with earlier runs -- absorption uses the field below.
        "solar_self_consumption_mwh": float(y1.annual_solar_self_consumption_kwh) / 1000.0,
        # Solar the site actually absorbed: neither exported nor curtailed,
        # battery-routed energy included. This is what a rooftop licence priced
        # on "renewable absorption into the load" is written against.
        "solar_absorbed_mwh": float(y1.annual_solar_absorbed_kwh) / 1000.0,
        "solar_curtailed_mwh": float(y1.annual_solar_curtailed_kwh) / 1000.0,
        "absorption_pct": (100.0 * y1.annual_solar_absorbed_kwh
                           / max(y1.annual_solar_generation_kwh, 1e-9)),
        "absorption_pct_direct_only": (100.0 * y1.annual_solar_self_consumption_kwh
                                       / max(y1.annual_solar_generation_kwh, 1e-9)),
        # Exported and curtailed energy are both worth $0 (feed-in is $0/MWh
        # across every vendored FY), and the LP's tie-breaker prices export but
        # not curtailment, so the split between them is solver-dependent while
        # the total is not. Report the total; absorption is built on it.
        "spill_mwh": float(y1.grid_export_kwh.sum()) / 1000.0,
        "spill_total_mwh": (float(y1.grid_export_kwh.sum())
                            + float(y1.annual_solar_curtailed_kwh)) / 1000.0,
        "grid_import_mwh": float(y1.grid_import_kwh.sum()) / 1000.0,
        "renewable_pct": float(y1.renewable_penetration_year1),
        "ircr_capacity_mw": float(y1.ircr_capacity_mw),
        "peak_kva_with_system": peak_kva,
        "bess_throughput_mwh": float(y1.annual_bess_throughput_kwh) / 1000.0,
        "bess_cycles": float(y1.bess_cycles_year1),
        "bess_charge_mwh": charge_total / 1000.0,
        "bess_charge_from_surplus_mwh": charge_from_surplus / 1000.0,
        "with_system_breakdown": {k: float(v) for k, v in y1.with_system_breakdown.items()},
        "baseline_breakdown": {k: float(v) for k, v in y1.baseline_breakdown.items()},
        # Per-year series the developer overlay bills on. renewable_supplied_kwh
        # is load - grid_import, i.e. everything the system served, and is the
        # PPA volume.
        "kpi_by_year": {
            "renewable_supplied_kwh": [float(k.renewable_supplied_kwh)
                                       for k in plr.annual_kpi_by_year],
            "solar_generation_kwh": [float(k.solar_generation_kwh)
                                     for k in plr.annual_kpi_by_year],
            "solar_export_kwh": [float(k.solar_export_kwh)
                                 for k in plr.annual_kpi_by_year],
            "grid_import_kwh": [float(k.grid_import_kwh)
                                for k in plr.annual_kpi_by_year],
            "load_kwh": [float(k.load_kwh) for k in plr.annual_kpi_by_year],
        },
        "runtime_seconds": time.perf_counter() - t0,
    }


def _incremental(cell: dict, ref: dict, discount_rate: float) -> dict:
    """Difference a cell's cashflow stream against the status-quo cell."""
    n = min(len(cell["cashflows"]), len(ref["cashflows"]))
    delta_cf = [cell["cashflows"][i] - ref["cashflows"][i] for i in range(n)]
    d_capex = cell["capex_aud"] - ref["capex_aud"]
    d_sav = cell["savings_year1"] - ref["savings_year1"]
    d_gen = cell["solar_generation_mwh"] - ref["solar_generation_mwh"]
    d_self = cell["solar_self_consumption_mwh"] - ref["solar_self_consumption_mwh"]
    d_absorbed = cell["solar_absorbed_mwh"] - ref["solar_absorbed_mwh"]
    dkw = cell["delta_kw"]
    r = irr(delta_cf)
    pb = payback_years(delta_cf)
    return {
        "delta_kw": dkw,
        "delta_capex_aud": d_capex,
        "delta_absorbed_mwh": d_absorbed,
        "absorption_pct": cell["absorption_pct"],
        "delta_savings_year1_aud": d_sav,
        "delta_cashflows": delta_cf,
        "incremental_npv_aud": npv(delta_cf, discount_rate),
        "incremental_irr_pct": None if r is None else r * 100.0,
        "incremental_payback_years": None if pb is None else pb,
        "delta_generation_mwh": d_gen,
        "delta_self_consumption_mwh": d_self,
        "delta_spill_mwh": cell["spill_mwh"] - ref["spill_mwh"],
        "marginal_absorption_pct": (100.0 * d_self / d_gen) if dkw > 0 and d_gen > 1e-9 else None,
        "savings_per_kw_year1": (d_sav / dkw) if dkw > 0 else None,
        "capex_per_kw": (d_capex / dkw) if dkw > 0 else None,
    }


def _step_absorption(increments: list) -> None:
    """Annotate each increment with the marginal absorption of its own 50 kW step."""
    for i, inc in enumerate(increments):
        if i == 0:
            inc["step_absorption_pct"] = None
            inc["step_savings_per_kw"] = None
            continue
        prev = increments[i - 1]
        d_gen = inc["delta_generation_mwh"] - prev["delta_generation_mwh"]
        d_self = inc["delta_self_consumption_mwh"] - prev["delta_self_consumption_mwh"]
        d_kw = inc["delta_kw"] - prev["delta_kw"]
        d_sav = inc["delta_savings_year1_aud"] - prev["delta_savings_year1_aud"]
        inc["step_absorption_pct"] = (100.0 * d_self / d_gen) if d_gen > 1e-9 else None
        inc["step_savings_per_kw"] = (d_sav / d_kw) if d_kw > 0 else None


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--load", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--existing-kwp", type=float, default=465.0)
    p.add_argument("--existing-bess-kwh", type=float, default=450.0)
    p.add_argument("--increment-max", type=float, default=400.0)
    p.add_argument("--increment-step", type=float, default=50.0)
    p.add_argument("--azimuth", type=int, default=0)
    p.add_argument("--project-life-years", type=int, default=20)
    p.add_argument("--battery-replacement-year", type=int, default=10,
                   help="project year the existing BESS is replaced (0 disables)")
    p.add_argument("--shift-days", type=int, default=364,
                   help="advance the load index by N days so year 1 prices on "
                        "vendored FY price lists. 364 = 52 weeks, which "
                        "preserves day-of-week alignment exactly. 0 disables.")
    p.add_argument("--voltage", default="LV")
    p.add_argument("--power-factor", type=float, default=0.9)
    p.add_argument("--no-per-cell-tariff", action="store_true")
    p.add_argument("--tariff", default=None,
                   help="force this tariff for baseline and every cell, "
                        "overriding the cheapest-tariff pick")
    p.add_argument("--exclude-rt5-rt6", action="store_true")
    p.add_argument("--yaml", type=Path, default=Path(DEFAULT_COST_STACK_YAML))
    p.add_argument("--untiered-future-pricing", action="store_true",
                   help="leave stack.py's untiered demand fallback in place "
                        "for FYs beyond the vendored price lists (engine "
                        "default; over-charges tiered demand tariffs)")
    p.add_argument("--workers", type=int, default=1)
    p.add_argument("--extra-increments", type=float, nargs="+", default=None,
                   help="extra increment sizes merged into the regular sweep, "
                        "for a size that does not fall on the step grid "
                        "(e.g. --extra-increments 380)")
    p.add_argument("--only", type=float, nargs="*", default=None,
                   help="evaluate only these increments (debug/timing)")
    args = p.parse_args(argv)

    latest_vendored_fy = None
    if not args.untiered_future_pricing:
        latest_vendored_fy = enable_tiered_future_pricing()
    load = load_profile(args.load)
    original_span = (str(load.index[0]), str(load.index[-1]))
    if args.shift_days:
        # compute_cost_stack prices network per FY and falls back to escalated
        # rates for any FY with no vendored price list — and that fallback
        # ignores demand tiering, so it badly over-charges tiered demand
        # tariffs. A CY2025 profile puts half the year in FY2024-25, which is
        # not vendored. Advancing by whole weeks lands both halves on the
        # vendored FY2026/FY2027 lists while preserving day-of-week alignment
        # exactly, which matters for the weekday-only IRCR window and for
        # demand peaks.
        load = load.set_axis(load.index + pd.Timedelta(days=args.shift_days))
    site = SiteStandingData(
        tni="WMUR", voltage=args.voltage, assumed_power_factor=args.power_factor,
    )
    cost_inputs = load_cost_stack(args.yaml)
    include_rt5_rt6 = not args.exclude_rt5_rt6
    last = pd.Timestamp(load.index[-1])
    fy_end = last.year + (1 if last.month > 6 else 0)
    sel = select_cheapest_tariff(load, site, fy_end=fy_end,
                                 include_rt5_rt6=include_rt5_rt6)
    tariff = args.tariff or sel.chosen or "RT36"
    project_start = pd.Timestamp(load.index[0]).normalize()

    profile = helioscope_profile(args.azimuth, target_index=load.index)

    # The battery is sunk — already paid for — so its year-0 capex is zero while
    # its opex and mid-life replacement stay real.
    finance = FinanceConfig(
        project_life_years=args.project_life_years,
        capex_bess_per_kwh=0.0,
    )
    aug_year = args.battery_replacement_year or None
    aug_capex = 0.0
    replacement_cy = None
    replacement_nominal = None
    if aug_year:
        # replay.py:252 escalates augmentation_capex_per_kwh at
        # opex_escalation_pct, so de-escalate the YAML's replacement-year price
        # to land on the intended nominal figure in the replacement year.
        replacement_cy = project_start.year + aug_year - 1
        replacement_nominal = resolve_rate(
            cost_inputs.developer.bess_replacement_cost_per_kwh_cy, replacement_cy
        )
        aug_capex = replacement_nominal / (
            1 + finance.opex_escalation_pct / 100.0
        ) ** (aug_year - 1)

    steps = [args.increment_step * i
             for i in range(int(args.increment_max / args.increment_step) + 1)]
    if args.extra_increments:
        # Merge off-grid sizes into the sweep. Sorting matters: _step_absorption
        # walks *adjacent* increments, so an inserted 380 must re-chain the
        # marginal series as 350->380->400, not 350->400.
        steps = sorted(set(steps) | {float(x) for x in args.extra_increments})
    if args.only is not None:
        steps = list(args.only)
    assert steps == sorted(set(steps)), "sweep must be sorted and unique"

    print("load          : %s  %.1f MWh, peak %.1f kW, %d intervals"
          % (args.load.name, load.sum() / 1000, load.max() * 2, len(load)))
    if args.shift_days:
        print("date shift    : +%d days -> %s .. %s (was %s ..)"
              % (args.shift_days, load.index[0], load.index[-1], original_span[0]))
    print("tariff        : %s (baseline, FY%d)" % (tariff, fy_end))
    print("existing plant: %.0f kWp PV + %.0f kWh BESS (sunk)"
          % (args.existing_kwp, args.existing_bess_kwh))
    print("solar profile : helioscope az %d (%.1f kWh/kWp/yr)"
          % (args.azimuth, profile.sum()))
    if aug_year:
        print("BESS replace  : project year %d (CY%d), $%.2f/kWh nominal "
              "-> $%.2f/kWh year-0 input"
              % (aug_year, replacement_cy, replacement_nominal, aug_capex))
    print("increments    : %s kWp" % [int(s) for s in steps])
    print()

    kw = dict(
        load=load, profile=profile, site=site, cost_inputs=cost_inputs,
        finance=finance, tariff=tariff, existing_kwp=args.existing_kwp,
        bess_kwh=args.existing_bess_kwh, aug_year=aug_year, aug_capex=aug_capex,
        project_start=project_start,
        per_cell_tariff=not args.no_per_cell_tariff,
        fy_end=fy_end, include_rt5_rt6=include_rt5_rt6,
    )

    def _log(c):
        print("  +%4.0f kWp -> savings $%10s  gen %7.1f MWh  spill %6.1f MWh  "
              "tariff %-5s (%.1fs)"
              % (c["delta_kw"], format(round(c["savings_year1"]), ","),
                 c["solar_generation_mwh"], c["spill_mwh"],
                 c["tariff_scenario"], c["runtime_seconds"]))

    cells = []
    if args.workers > 1:
        with ProcessPoolExecutor(max_workers=args.workers) as ex:
            futs = [(s, ex.submit(evaluate_cell, s, **kw)) for s in steps]
            for s, f in futs:
                c = f.result()
                cells.append(c)
                _log(c)
    else:
        for s in steps:
            c = evaluate_cell(s, **kw)
            cells.append(c)
            _log(c)

    cells.sort(key=lambda c: c["delta_kw"])
    ref = next((c for c in cells if c["delta_kw"] == 0.0), None)
    increments = []
    if ref is not None:
        increments = [_incremental(c, ref, finance.discount_rate) for c in cells]
        _step_absorption(increments)

    payload = {
        "meta": {
            "load_file": str(args.load),
            "original_span": list(original_span),
            "shift_days": args.shift_days,
            "annual_mwh": float(load.sum()) / 1000.0,
            "peak_kw": float(load.max()) * 2.0,
            "interval_count": int(len(load)),
            "first_interval": str(load.index[0]),
            "last_interval": str(load.index[-1]),
            "baseline_tariff": tariff,
            "tariff_forced": args.tariff,
            "tiered_future_pricing": not args.untiered_future_pricing,
            "latest_vendored_fy": latest_vendored_fy,
            "fy_end": fy_end,
            "project_start": str(project_start),
            "existing_kwp": args.existing_kwp,
            "existing_bess_kwh": args.existing_bess_kwh,
            "existing_bess_kw": args.existing_bess_kwh * BESS_C_RATE,
            "azimuth": args.azimuth,
            "solar_kwh_per_kwp": float(profile.sum()),
            "dc_ac_ratio": DC_AC_RATIO,
            "project_life_years": args.project_life_years,
            "discount_rate": finance.discount_rate,
            "capex_solar_per_kw": finance.capex_solar_per_kw,
            "opex_solar_per_kw_year": finance.opex_solar_per_kw_year,
            "opex_bess_per_kwh_year": finance.opex_bess_per_kwh_year,
            "opex_escalation_pct": finance.opex_escalation_pct,
            "battery_replacement_year": aug_year,
            "battery_replacement_cy": replacement_cy,
            "battery_replacement_per_kwh_nominal": replacement_nominal,
            "per_cell_tariff": not args.no_per_cell_tariff,
            "tariff_candidates": [
                {"code": c.code, "eligible": c.eligible, "reason": c.reason,
                 "annual_aud": c.annual_aud}
                for c in sel.candidates
            ],
        },
        "cells": cells,
        "increments": increments,
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    print("\nwrote %s" % args.out)
    return 0


if __name__ == "__main__":
    sys.exit(main())
