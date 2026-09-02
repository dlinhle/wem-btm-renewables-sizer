"""Developer economics of an additional PV increment at a fixed PPA price.

The sizing half (`l56_pv_increment.py`) answers "what does another N kWp do to
the site's bill". This answers "should the developer build it", given that the
developer has **already funded** the existing array and battery -- that capex is
sunk and plays no part in the decision.

Three things make this more than a spreadsheet:

**Sunk plant.** Only incremental cashflows count. Capex, opex and the year-10
battery replacement all cancel when a cell is differenced against the delta=0
reference, which `l56_pv_increment.py::_incremental` already does. The developer
fee, debt and asset-management fee are struck on incremental capex only.

**Rooftop rent does not scale linearly.** The licence rate is a function of
*whole-site* absorption applied to *total* kWp, so adding panels both adds rent
(more kWp) and removes it (lower absorption drops the rate on the sunk array
too). Incremental rent is therefore a difference of two whole-site rents, never
`rate x delta_kWp`. The second effect is large -- roughly 40 % of the first --
and near the top of the sweep it can make the marginal rent almost nil.

**Absorption means "not curtailed or exported".** Solar that charges the battery
and is discharged against load later *is* absorbed. The engine's
`annual_solar_self_consumption_kwh` subtracts battery charging and so measures
direct solar-to-load only; this script uses `annual_solar_absorbed_kwh`.

    python scripts/l56_pv_developer.py --results <run>/results.json \\
        --out <run>/developer.json --ppa 0.29 --term 20 \\
        --rental-scale scripts/l56_rental_scale.json
"""
from __future__ import annotations

import argparse
import datetime as dt
import json
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.optimiser import developer as D  # noqa: E402
from wem_solar_bess_optimiser.optimiser.finance import irr, npv, payback_years  # noqa: E402

DEFAULT_SCALE_FILE = REPO / "scripts" / "l56_rental_scale.json"


def base_date_factor(base: str, start: str, cpi_from: float | None,
                     cpi_to: float | None, cpi_to_date: str | None,
                     forward_pct: float) -> tuple[float, dict]:
    """Escalation between the price base date and the operation start date.

    Prices quoted at ``base`` have already moved by ``start``. Where actual CPI
    is supplied it carries the historical leg and the forward rate covers only
    the remainder, so the known past is never overwritten by a forecast.
    """
    b, st = pd.Timestamp(base), pd.Timestamp(start)
    months = (st.year - b.year) * 12 + (st.month - b.month)
    fwd = 1.0 + forward_pct / 100.0
    if cpi_from and cpi_to and cpi_to_date:
        cd = pd.Timestamp(cpi_to_date)
        actual_months = (cd.year - b.year) * 12 + (cd.month - b.month)
        actual = cpi_to / cpi_from
        rest_months = max(months - actual_months, 0)
        factor = actual * fwd ** (rest_months / 12.0)
        detail = {
            "method": "actual CPI to %s, then %.2f%%/yr" % (cpi_to_date, forward_pct),
            "cpi_from": cpi_from, "cpi_to": cpi_to, "cpi_to_date": cpi_to_date,
            "actual_pct": 100.0 * (actual - 1.0),
            "actual_months": actual_months, "forward_months": rest_months,
        }
    else:
        factor = fwd ** (months / 12.0)
        detail = {"method": "%.2f%%/yr proxy (no actual CPI supplied)" % forward_pct,
                  "actual_months": 0, "forward_months": months}
    detail.update({"base_date": base, "operation_start": start,
                   "months": months, "factor": factor,
                   "uplift_pct": 100.0 * (factor - 1.0)})
    return factor, detail
ABSORPTION_FLOOR_PCT = 65.0          # reference line only; the rate clamps here


# ---------------------------------------------------------------------------
# Rooftop rent
# ---------------------------------------------------------------------------

def rental_rate(scale: dict[float, float], absorption_pct: float) -> float:
    """$/kWp/yr for a given absorption. Delegates to the shipped interpolator
    so clamping behaviour is never re-derived here."""
    return float(D._interp_rental_rate(scale, absorption_pct))


def whole_site_rent(scale: dict[float, float], absorption_pct: float,
                    total_kwp: float) -> dict:
    """Year-1 whole-site rent, plus the pieces the report needs to explain it."""
    rate = rental_rate(scale, absorption_pct)
    lo, hi = min(scale), max(scale)
    return {
        "absorption_pct": absorption_pct,
        "rate_per_kwp": rate,
        "total_kwp": total_kwp,
        "rent_year1_aud": rate * total_kwp,
        "rate_is_clamped_low": absorption_pct <= lo,
        "rate_is_clamped_high": absorption_pct >= hi,
    }


def incremental_rent(scale, cell, ref, *, ratchet: bool) -> dict:
    """Δrent = whole-site rent at the increment − whole-site rent as it stands.

    Decomposed so the report can show why it is not `rate x delta_kWp`:

        Δrent = rate(a_new) x Δ_kWp          <- (a) more roof, at the new rate
              + [rate(a_new) − rate(a_ref)] x kWp_ref   <- (b) rate dilution on
                                                           the sunk array

    (b) is negative whenever absorption falls, which it always does here.
    """
    cur = whole_site_rent(scale, cell["absorption_pct"], cell["total_kwp"])
    base = whole_site_rent(scale, ref["absorption_pct"], ref["total_kwp"])
    delta_kwp = cell["total_kwp"] - ref["total_kwp"]

    rent_now = cur["rent_year1_aud"]
    if ratchet and rent_now < base["rent_year1_aud"]:
        # A landowner will not sign a licence whose rent shrinks when the
        # developer covers more roof. Floor it at the incumbent rent.
        rent_now = base["rent_year1_aud"]

    d_rent = rent_now - base["rent_year1_aud"]
    naive = cur["rate_per_kwp"] * delta_kwp
    dilution = (cur["rate_per_kwp"] - base["rate_per_kwp"]) * ref["total_kwp"]
    return {
        **cur,
        "rent_reference_year1_aud": base["rent_year1_aud"],
        "reference_rate_per_kwp": base["rate_per_kwp"],
        "reference_absorption_pct": base["absorption_pct"],
        "rent_whole_site_year1_aud": cur["rent_year1_aud"],
        "rent_applied_year1_aud": rent_now,
        "delta_rent_year1_aud": d_rent,
        "naive_rate_x_delta_aud": naive,
        "rate_dilution_aud": dilution,
        "dilution_share_of_naive_pct": (100.0 * abs(dilution) / naive) if naive else 0.0,
        "ratchet_binding": ratchet and cur["rent_year1_aud"] < base["rent_year1_aud"],
        "below_absorption_floor": cell["absorption_pct"] < ABSORPTION_FLOOR_PCT,
    }


# ---------------------------------------------------------------------------
# The incremental developer cashflow
# ---------------------------------------------------------------------------

class _Shim:
    """Duck-typed stand-in for the stage-1 result `_build_price_point` expects.

    It reads exactly five attributes, so a namespace is safer than fabricating
    a full ConfigFullResult: `capex_aud`, `opex_by_year`, and three year-1
    figures off `.year1`.
    """

    class _Y1:
        def __init__(self, baseline, with_system, greenpower):
            self.baseline_cost_year1 = baseline
            self.with_system_cost_year1 = with_system
            self.renewable_product_cost_year1 = greenpower

    def __init__(self, capex, opex_by_year, baseline, with_system, greenpower):
        self.capex_aud = capex
        self.opex_by_year = opex_by_year
        self.year1 = self._Y1(baseline, with_system, greenpower)


def renewable_by_year(cell: dict, n_years: int) -> list[float]:
    """PPA billing volume per year: renewable energy delivered to load."""
    series = cell["kpi_by_year"]["renewable_supplied_kwh"]
    out = list(series[:n_years])
    while len(out) < n_years:            # replay pads on early break
        out.append(out[-1] if out else 0.0)
    return [float(x) for x in out]


def evaluate_increment(cell, ref, *, dev, finance, project_start, ppa_price,
                       scale, ratchet, discount_rate, n_years,
                       base_factor: float = 1.0) -> dict:
    d_kw = cell["delta_kw"]
    capex_inc = cell["capex_aud"] - ref["capex_aud"]
    opex_inc = [c - r for c, r in zip(cell["opex_by_year"], ref["opex_by_year"])][:n_years]

    ren_cell = renewable_by_year(cell, n_years)
    ren_ref = renewable_by_year(ref, n_years)
    ren_inc = [c - r for c, r in zip(ren_cell, ren_ref)]

    rent = incremental_rent(scale, cell, ref, ratchet=ratchet)
    components = grid_bill_components(cell, ref, ren_inc[0] if ren_inc else 0.0)
    esc = dev.rooftop_rental_escalation_pct / 100.0
    rent_by_year = [rent["delta_rent_year1_aud"] * base_factor * (1.0 + esc) ** y
                    for y in range(n_years)]

    debt = capex_inc * dev.ltc_pct / 100.0
    debt_sched = D._amortising_debt_schedule(
        debt, dev.debt_rate_pct, dev.debt_tenor_years, n_years)

    shim = _Shim(capex_inc, opex_inc,
                 cell["baseline_cost_year1"], cell["with_system_cost_year1"],
                 cell["with_system_breakdown"].get("renewable_product", 0.0))

    ppa_at_start = ppa_price * base_factor
    pp = D._build_price_point(
        ppa_at_start, cfg=shim, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched,
        replacements={},               # the sunk battery's replacement cancels
        renewable_kwh_by_year=ren_inc,
        rooftop_rent_by_year=rent_by_year,
    )

    inv_cf = list(pp.investor_project_cashflows)
    eq_cf = list(pp.equity_cashflows)
    dev_fee = pp.dev_fee_aud
    equity = pp.equity_aud

    # Same deal with the rent switched off, to price the licence in IRR points.
    pp_no_rent = D._build_price_point(
        ppa_at_start, cfg=shim, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, replacements={},
        renewable_kwh_by_year=ren_inc, rooftop_rent_by_year=None)

    # The PPA that just clears the developer's equity hurdle. Together with the
    # customer's incremental breakeven this brackets the prices at which a deal
    # exists at all: floor below ceiling means there is room, floor above
    # ceiling means no price closes and the structure has to change.
    # Solved floors come back in start-date dollars; divide by the base factor
    # to state them on the same basis as the quoted price.
    ppa_floor = D._ppa_min_for_irr_target(
        dev.min_equity_irr_pct, cfg=shim, dev=dev, finance=finance,
        project_start=project_start, debt_sched=debt_sched, replacements={},
        renewable_kwh_by_year=ren_inc, rooftop_rent_by_year=rent_by_year)
    if ppa_floor is not None:
        ppa_floor = ppa_floor / base_factor

    # ---- customer, both bases ---------------------------------------------
    d_sav = cell["savings_year1"] - ref["savings_year1"]
    # The customer pays the escalated price, so test against that.
    be_inc = D._ppa_max_for_customer_savings(d_sav, ren_inc[0]) / base_factor
    net_inc = d_sav - ppa_at_start * ren_inc[0]
    be_ws = D._ppa_max_for_customer_savings(cell["savings_year1"], ren_cell[0]) / base_factor
    net_ws = cell["savings_year1"] - ppa_at_start * ren_cell[0]
    net_ws_ref = ref["savings_year1"] - ppa_at_start * ren_ref[0]

    return {
        "delta_kw": d_kw,
        "total_kwp": cell["total_kwp"],
        "tariff_scenario": cell["tariff_scenario"],
        "tariff_switched_vs_reference": cell["tariff_scenario"] != ref["tariff_scenario"],
        "capex_inc_aud": capex_inc,
        "capex_per_kw": capex_inc / d_kw if d_kw else None,
        "dev_fee_aud": pp.dev_fee_aud,
        "debt_aud": pp.debt_aud,
        "equity_aud": pp.equity_aud,
        "lvr_pct": pp.lvr_pct,
        "amc_by_year": list(pp.amc_by_year),
        "ppa_revenue_by_year": list(pp.ppa_revenue_by_year),
        "rent": rent,
        "grid_bill_components": components,
        "rent_by_year": rent_by_year,
        "opex_inc_by_year": opex_inc,
        "renewable_kwh_inc_by_year": ren_inc,
        "renewable_kwh_inc_year1": ren_inc[0],
        "ppa_price_at_start_per_kwh": ppa_at_start,
        "ppa_revenue_year1_aud": ppa_at_start * ren_inc[0],
        "developer_project_irr_pct": pp.investor_project_irr_pct,
        "equity_irr_pct": pp.equity_irr_pct,
        "developer_project_irr_pct_no_rent": pp_no_rent.investor_project_irr_pct,
        "equity_irr_pct_no_rent": pp_no_rent.equity_irr_pct,
        "irr_cost_of_rent_pp": (
            None if (pp_no_rent.equity_irr_pct is None or pp.equity_irr_pct is None)
            else pp_no_rent.equity_irr_pct - pp.equity_irr_pct),
        "year1_equity_yield_pct": pp.year1_equity_yield_pct,
        "avg_life_equity_yield_pct": pp.avg_life_equity_yield_pct,
        "developer_npv_aud": npv(inv_cf, discount_rate),
        "equity_npv_aud": npv(eq_cf, discount_rate),
        "equity_payback_years": payback_years(eq_cf),
        "investor_cashflows": inv_cf,
        "equity_cashflows": eq_cf,
        # Year-0 aligned like the cashflow arrays (21 entries, [0]=0.0), not a
              # 20-entry by-year series -- named to match.
        "debt_service_cashflows": list(pp.debt_service_cashflows),
        "ppa_floor_for_equity_hurdle_per_kwh": ppa_floor,
        "customer": {
            "inc_savings_year1_aud": d_sav,
            "inc_renewable_kwh_year1": ren_inc[0],
            "inc_breakeven_ppa_per_kwh": be_inc,
            "inc_net_at_ppa_aud": net_inc,
            "inc_headroom_c_per_kwh": (be_inc - ppa_price) * 100.0,
            "inc_passes": net_inc >= 0.0,
            "whole_site_savings_year1_aud": cell["savings_year1"],
            "whole_site_renewable_kwh_year1": ren_cell[0],
            "whole_site_breakeven_ppa_per_kwh": be_ws,
            "whole_site_net_at_ppa_aud": net_ws,
            "whole_site_net_delta_vs_reference_aud": net_ws - net_ws_ref,
            "whole_site_passes": net_ws >= 0.0,
        },
    }


# ---------------------------------------------------------------------------

# Cost-stack components, in the order the report reads them: the two that
# carry the saving first, then network, then the levies that ride on volume.
COMPONENT_ORDER = ("energy", "ircr", "network", "renewable_product", "stc",
                   "market_fees", "ess", "lgc", "export_revenue")

# `losses_uplift` is NOT additive. `stack.py:315` re-splits the DLF x TLF uplift
# proportionally back into the volumetric components (energy, lgc, stc, ess,
# market fees, renewable product) and reports the total separately as
# information. Summing it with the others double-counts it -- on this site by
# about $18k on the baseline bill.
MEMO_COMPONENTS = ("losses_uplift",)


def grid_bill_components(cell: dict, ref: dict, renewable_delta_kwh: float) -> dict:
    """How the grid bill is built, and what the system changes about it.

    The bill is `compute_cost_stack` evaluated twice per year -- once on the raw
    load (the no-system baseline) and once on the post-dispatch residual import.
    Three views matter:

    * `delta_vs_baseline`  -- what the whole installation saves against no system
    * `delta_vs_reference` -- what the *expansion* saves on top of the existing
      array, which is the only part the increment can claim
    * `marginal_c_per_kwh` -- that expansion saving per added renewable kWh,
      which is exactly the customer's incremental ceiling
    """
    base = cell["baseline_breakdown"]
    with_sys = cell["with_system_breakdown"]
    ref_sys = ref["with_system_breakdown"]
    keys = [k for k in COMPONENT_ORDER if k in base] + [
        k for k in base
        if k not in COMPONENT_ORDER and k not in MEMO_COMPONENTS and k != "total"]
    out = {}
    for k in list(keys) + [k for k in MEMO_COMPONENTS if k in base]:
        d_ref = with_sys.get(k, 0.0) - ref_sys.get(k, 0.0)
        out[k] = {
            "is_memo": k in MEMO_COMPONENTS,
            "baseline_aud": base.get(k, 0.0),
            "with_system_aud": with_sys.get(k, 0.0),
            "delta_vs_baseline_aud": with_sys.get(k, 0.0) - base.get(k, 0.0),
            "delta_vs_reference_aud": d_ref,
            "marginal_c_per_kwh": (-d_ref / renewable_delta_kwh * 100.0
                                   if renewable_delta_kwh else 0.0),
        }
    # The additive components must reconstruct the bill exactly; if they stop
    # doing so, a component has been added to the stack and this breakdown is
    # silently wrong.
    for field, want in (("baseline_aud", base["total"]),
                        ("with_system_aud", with_sys["total"])):
        got = sum(out[k][field] for k in keys)
        if abs(got - want) > 1.0:
            raise AssertionError(
                "grid-bill components do not reconstruct the %s total: "
                "%.2f vs %.2f (a component may have been added to the stack, "
                "or a memo line counted as additive)" % (field, got, want))
    out["total"] = {
        "is_memo": False,
        "baseline_aud": base["total"],
        "with_system_aud": with_sys["total"],
        "delta_vs_baseline_aud": with_sys["total"] - base["total"],
        "delta_vs_reference_aud": with_sys["total"] - ref_sys["total"],
        "marginal_c_per_kwh": (-(with_sys["total"] - ref_sys["total"])
                               / renewable_delta_kwh * 100.0
                               if renewable_delta_kwh else 0.0),
    }
    return out


def grid_cost_assumptions(cost_inputs, fy: int, cap_year: int) -> dict:
    """Every input that prices a kilowatt-hour of grid import, resolved to the
    year this study runs in, so the report can state them without re-reading
    the YAML."""
    from wem_solar_bess_optimiser.utils.intervals import resolve_rate as rr
    ci = cost_inputs
    tou = [{"name": w.name, "start": w.start_hhmm, "end": w.end_hhmm,
            "days": w.days_of_week, "rate_per_mwh": rr(w.rate_fy, fy)}
           for w in (ci.energy_pricing.tou_windows or [])]
    return {
        "fy_end": fy, "cap_year_end": cap_year,
        "energy": {
            "mode": ci.energy_pricing.mode,
            "flat_per_mwh": rr(ci.energy_pricing.flat_rate_fy, fy),
            "tou_windows": tou,
            "escalation_pct": ci.energy_pricing.flat_rate_fy.escalation_rate_pct,
        },
        "network": {
            "source": "vendored Western Power price list",
            "note": "tariff auto-selected on the residual import; charges are the "
                    "published fixed, demand and volumetric components",
        },
        "ircr": {
            "mode_configured": ci.ircr.mode,
            "mode_used": "window_proxy",
            "window": "%s-%s weekdays, hot season (1 Dec - 31 Mar)" % (
                ci.ircr.window_proxy_override_start_hour or "17:00",
                ci.ircr.window_proxy_override_end_hour or "19:00"),
            "top_n": ci.ircr.window_proxy_top_n,
            "tdl_ratio": rr(ci.ircr.tdl_ratio_cap, cap_year),
            "total_ratio": rr(ci.ircr.total_ratio_cap, cap_year),
            "srcc_pct": rr(ci.ircr.srcc_pct_cap, cap_year),
            "rcp_per_mw_year": rr(ci.ircr.rcp_dollars_per_mw_year_cap, cap_year),
            "formula": "capacity MW = median(top-N in-window MW) x TDL x total "
                       "x (1 + SRCC); charge = capacity MW x RCP",
        },
        "ess": {"per_mwh": rr(ci.ess.rate_per_mwh_fy, fy),
                "escalation_pct": ci.ess.rate_per_mwh_fy.escalation_rate_pct},
        "market_fees": {"per_mwh": rr(ci.market_fees.rate_per_mwh_fy, fy),
                        "escalation_pct": ci.market_fees.rate_per_mwh_fy.escalation_rate_pct},
        "lgc": {"rpp_pct": rr(ci.lgc.rpp_pct_cy, fy),
                "spot_per_certificate": rr(ci.lgc.spot_price_cy, fy)},
        "stc": {"stp_pct": rr(ci.stc.stp_pct_cy, fy),
                "spot_per_certificate": rr(ci.stc.spot_price_cy, fy),
                "phaseout_year": ci.stc.phaseout_year},
        "renewable_product": {"mode": ci.renewable_product.mode,
                              "premium_per_mwh": rr(
                                  ci.renewable_product.premium_per_mwh_fy, fy)},
        "losses": {"dlf": rr(ci.losses.dlf_fy, fy), "tlf": rr(ci.losses.tlf_fy, fy),
                   "applied_to_volumetric": ci.losses.apply_dlf_tlf_to_volumetric,
                   "combined": rr(ci.losses.dlf_fy, fy) * rr(ci.losses.tlf_fy, fy)},
        "export": {"feed_in_per_mwh": rr(ci.export_pricing.feed_in_per_mwh_fy, fy)},
        "grid_import_cost_multiplier": ci.grid_import_cost_multiplier,
    }


def whole_of_array_customer(cell: dict, ppa_price: float, n_years: int,
                            target_saving_pct: float = 10.0,
                            base_factor: float = 1.0) -> dict:
    """The customer's position with the existing plant included.

    The incremental test asks whether the *added* panels are worth the PPA. This
    asks the question a customer actually signs against: with the whole
    installation -- existing array, existing battery and the increment -- what
    do they pay in total, and how does that compare with having no system at
    all?

        total cost = grid bill under the system + PPA payments
        saving     = no-system bill - total cost

    The PPA volume is renewable delivered to load (load - grid import), so
    battery round-trip losses are already borne by the developer: a kWh of solar
    charged into the battery bills as the ~0.92 kWh that comes back out.
    """
    base = cell["baseline_cost_year1"]
    grid = cell["with_system_cost_year1"]
    ren = renewable_by_year(cell, n_years)[0]
    ppa_cost = ppa_price * base_factor * ren
    total = grid + ppa_cost
    saving = base - total
    # A small part of what is billed came out of a battery charged from the grid
    # rather than from PV -- real energy delivered, but not renewable.
    charged = cell.get("bess_charge_mwh", 0.0) * 1000.0
    from_pv = cell.get("bess_charge_from_surplus_mwh", 0.0) * 1000.0
    grid_charged = max(charged - from_pv, 0.0)
    return {
        "delta_kw": cell["delta_kw"],
        "total_kwp": cell["total_kwp"],
        "baseline_cost_aud": base,
        "grid_bill_aud": grid,
        "ppa_volume_kwh": ren,
        "ppa_cost_aud": ppa_cost,
        "total_cost_aud": total,
        "saving_vs_no_system_aud": saving,
        "bill_change_pct": 100.0 * saving / base if base else 0.0,
        "breakeven_ppa_per_kwh": (base - grid) / ren / base_factor if ren else None,
        "ppa_for_target_saving_per_kwh": (
            (base - grid - target_saving_pct / 100.0 * base) / ren / base_factor
            if ren else None),
        "target_saving_pct": target_saving_pct,
        "grid_charged_kwh": grid_charged,
        "grid_charged_share_of_ppa_pct": 100.0 * grid_charged / ren if ren else 0.0,
    }


def load_scale(path: Path | None) -> tuple[dict[float, float], str]:
    p = Path(path or DEFAULT_SCALE_FILE)
    raw = json.loads(p.read_text(encoding="utf-8"))
    block = raw.get("rooftop_rental_scale_by_absorption_pct", raw)
    scale = {float(k): float(v) for k, v in block.items() if not str(k).startswith("_")}
    return scale, p.name


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, required=True)
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--ppa", type=float, required=True, help="$/kWh, year 1")
    ap.add_argument("--ppa-escalation", type=float, default=None,
                    help="%%/yr; default: the cost stack's developer block")
    ap.add_argument("--term", type=int, default=20)
    ap.add_argument("--rental-scale", type=Path, default=None)
    ap.add_argument("--rent-ratchet", action="store_true",
                    help="floor the rent at the incumbent whole-site rent, so "
                         "adding panels can never reduce what the landowner is paid")
    ap.add_argument("--yaml", type=Path, default=DEFAULT_COST_STACK_YAML)
    ap.add_argument("--allow-shipped-rental-scale", action="store_true")
    ap.add_argument("--escalation-base", default=None,
                    help="date the prices are quoted at, e.g. 2025-06-01")
    ap.add_argument("--operation-start", default=None,
                    help="date the system energises, e.g. 2026-10-01")
    ap.add_argument("--cpi-from", type=float, default=None,
                    help="CPI index at the escalation base date")
    ap.add_argument("--cpi-to", type=float, default=None,
                    help="CPI index at --cpi-to-date")
    ap.add_argument("--cpi-to-date", default=None,
                    help="date of --cpi-to, e.g. 2026-06-01")
    a = ap.parse_args(argv)

    res = json.loads(a.results.read_text(encoding="utf-8"))
    meta = res["meta"]
    # A shift is legitimate when the study deliberately starts the system on a
    # later date; what matters is which price list year 1 lands on. Only two
    # are vendored, so anything beyond them is escalated rather than published
    # and the reader has to be told.
    vendored = sorted(int(d.name.split("-")[0]) + 1
                      for d in (REPO / "src" / "wem_solar_bess_optimiser" / "data"
                                / "price_lists").iterdir() if d.is_dir())
    fy = int(meta.get("fy_end", 0))
    fy_is_vendored = fy in vendored
    if not fy_is_vendored:
        print("NOTE: year 1 lands in FY%d, which has no vendored price list "
              "(vendored: %s). Network prices for year 1 are escalated from FY%d "
              "rather than published." % (fy, ", ".join("FY%d" % v for v in vendored),
                                          max(vendored)), file=sys.stderr)

    cost_inputs = load_cost_stack(a.yaml)
    scale, scale_src = load_scale(a.rental_scale)
    shipped = cost_inputs.developer.rooftop_rental_scale_by_absorption_pct
    is_shipped = {float(k): float(v) for k, v in shipped.items()} == scale
    if is_shipped and not a.allow_shipped_rental_scale:
        print("error: the rental scale matches the shipped default. This study "
              "uses a client-supplied scale; pass --rental-scale, or "
              "--allow-shipped-rental-scale to override.", file=sys.stderr)
        return 2

    dev = cost_inputs.developer.model_copy(update={
        "rooftop_rental_scale_by_absorption_pct": scale,
        **({"ppa_escalation_pct": a.ppa_escalation} if a.ppa_escalation is not None else {}),
    })
    from wem_solar_bess_optimiser.domain.types import FinanceConfig
    finance = FinanceConfig(project_life_years=a.term, capex_bess_per_kwh=0.0)
    project_start = pd.Timestamp(meta["project_start"])

    if a.escalation_base and a.operation_start:
        base_factor, base_detail = base_date_factor(
            a.escalation_base, a.operation_start, a.cpi_from, a.cpi_to,
            a.cpi_to_date, dev.ppa_escalation_pct)
    else:
        base_factor, base_detail = 1.0, {
            "method": "none - prices treated as quoted at the operation start",
            "factor": 1.0, "uplift_pct": 0.0}

    cells = {c["delta_kw"]: c for c in res["cells"]}
    ref = cells[0.0]
    disc = meta["discount_rate"]

    incs = [evaluate_increment(cells[k], ref, dev=dev, finance=finance,
                               project_start=project_start, ppa_price=a.ppa,
                               scale=scale, ratchet=a.rent_ratchet,
                               discount_rate=disc, n_years=a.term,
                               base_factor=base_factor)
            for k in sorted(cells) if k > 0]

    woa = [whole_of_array_customer(cells[k], a.ppa, a.term, base_factor=base_factor)
           for k in sorted(cells)]
    ref_rent = whole_site_rent(scale, ref["absorption_pct"], ref["total_kwp"])
    hurdle = dev.min_equity_irr_pct
    viable = [i for i in incs
              if i["equity_irr_pct"] is not None and i["equity_irr_pct"] >= hurdle]
    payload = {
        "meta": {
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "source_results": str(a.results),
            "ppa_price_per_kwh": a.ppa,
            "ppa_price_basis": "quoted at %s" % (a.escalation_base or "operation start"),
            "ppa_price_at_start_per_kwh": a.ppa * base_factor,
            "escalation_base": base_detail,
            "ppa_escalation_pct": dev.ppa_escalation_pct,
            "ppa_term_years": a.term,
            "discount_rate": disc,
            "shift_days": meta.get("shift_days"),
            "fy_end": fy,
            "fy_end_is_vendored": fy_is_vendored,
            "vendored_price_list_fys": vendored,
            "existing_kwp": meta["existing_kwp"],
            "existing_bess_kwh": meta["existing_bess_kwh"],
            "sunk_note": "existing PV and BESS were funded by the same developer; "
                         "their capex is sunk and excluded from every figure here",
            "absorption_definition": "(generation - export - curtailment) / generation",
            "absorption_floor_pct": ABSORPTION_FLOOR_PCT,
            "rent_basis": "whole_site_absorption_x_total_kwp",
            "rent_ratchet": a.rent_ratchet,
            "rental_scale": scale,
            "rental_scale_source": scale_src,
            "rental_scale_is_shipped_default": is_shipped,
            "rooftop_rental_escalation_pct": dev.rooftop_rental_escalation_pct,
            "dev_fee_pct_of_capex": dev.dev_fee_pct_of_capex,
            "amc_pct_of_capex_per_year": dev.amc_pct_of_capex_per_year,
            "amc_basis": "incremental_capex",
            "ltc_pct": dev.ltc_pct,
            "debt_rate_pct": dev.debt_rate_pct,
            "debt_tenor_years": dev.debt_tenor_years,
            "min_equity_irr_pct": hurdle,
            "sinking_fund_included": False,
            "sinking_fund_note": "the existing battery's replacement is identical in "
                                 "every cell and cancels from the increment",
            "export_policy": "surplus exported or curtailed; feed-in is $0/MWh in "
                             "every vendored FY, so both are worth nothing",
            "grid_cost_assumptions": grid_cost_assumptions(
                cost_inputs, int(meta["fy_end"]), int(meta["fy_end"])),
            "blended_grid_cost_per_kwh": (ref["baseline_cost_year1"]
                                          / (meta["annual_mwh"] * 1000.0)),
        },
        "reference": {**ref_rent,
                      "savings_year1_aud": ref["savings_year1"],
                      "renewable_kwh_year1": renewable_by_year(ref, a.term)[0],
                      "solar_generation_mwh": ref["solar_generation_mwh"],
                      "solar_absorbed_mwh": ref["solar_absorbed_mwh"],
                      "solar_curtailed_mwh": ref["solar_curtailed_mwh"],
                      "absorption_pct_direct_only": ref["absorption_pct_direct_only"],
                      "absorption_understatement_pts": (
                          ref["absorption_pct"] - ref["absorption_pct_direct_only"]),
                      "grid_bill_components": grid_bill_components(
                          ref, ref, renewable_by_year(ref, a.term)[0]),
                      "component_share_of_saving_pct": {
                          k: (100.0 * (ref["baseline_breakdown"][k]
                                       - ref["with_system_breakdown"][k])
                              / (ref["baseline_breakdown"]["total"]
                                 - ref["with_system_breakdown"]["total"]))
                          for k in ref["baseline_breakdown"] if k != "total"}},
        "increments": incs,
        "whole_of_array_customer": woa,
        "summary": {
            "max_delta_equity_irr_above_floor": (
                max((i["delta_kw"] for i in viable), default=None)),
            "max_delta_customer_inc_positive": (
                max((i["delta_kw"] for i in incs if i["customer"]["inc_passes"]),
                    default=None)),
            "any_customer_inc_passes": any(i["customer"]["inc_passes"] for i in incs),
            "all_customer_whole_site_passes": all(
                i["customer"]["whole_site_passes"] for i in incs),
            "absorption_range_pct": [min(i["rent"]["absorption_pct"] for i in incs),
                                     max(i["rent"]["absorption_pct"] for i in incs)],
            "any_below_absorption_floor": any(
                i["rent"]["below_absorption_floor"] for i in incs),
            "whole_of_array_saving_at_status_quo_aud": woa[0]["saving_vs_no_system_aud"],
            "whole_of_array_any_size_saves": any(
                w["saving_vs_no_system_aud"] > 0 for w in woa),
            "whole_of_array_best_size_kw": max(
                woa, key=lambda w: w["saving_vs_no_system_aud"])["delta_kw"],
        },
    }
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(json.dumps(payload, indent=2, default=str), encoding="utf-8")

    # ---- provenance block --------------------------------------------------
    say = print
    say("=" * 96)
    say("Developer economics at $%.4f/kWh (esc %.1f%%/yr, %d-yr term)"
        % (a.ppa, dev.ppa_escalation_pct, a.term))
    say("=" * 96)
    if base_factor != 1.0:
        say("escalation base %s -> operation start %s (%d months): %s"
            % (base_detail["base_date"], base_detail["operation_start"],
               base_detail["months"], base_detail["method"]))
        say("  factor %.6f (+%.2f%%) -> PPA %.2fc quoted becomes %.2fc at energisation"
            % (base_factor, base_detail["uplift_pct"], a.ppa * 100,
               a.ppa * base_factor * 100))
    say("existing %.0f kWp + %.0f kWh, sunk. Rent: whole-site absorption x total kWp%s"
        % (meta["existing_kwp"], meta["existing_bess_kwh"],
           ", ratcheted" if a.rent_ratchet else ""))
    say("reference: %.1f%% absorption, $%.2f/kWp/yr, rent $%s/yr on %.0f kWp"
        % (ref_rent["absorption_pct"], ref_rent["rate_per_kwp"],
           format(ref_rent["rent_year1_aud"], ",.0f"), ref_rent["total_kwp"]))
    say("")
    say("%6s %7s %9s %10s %10s %8s %8s %9s %9s %9s"
        % ("dkWp", "absorp", "rate", "d_rent", "naive", "devIRR", "eqIRR",
           "custBE", "headroom", "custNet"))
    for i in incs:
        c, r = i["customer"], i["rent"]
        say("%6.0f %6.1f%% %9.2f %10s %10s %7s%% %7s%% %9.4f %+8.2fc %9s"
            % (i["delta_kw"], r["absorption_pct"], r["rate_per_kwp"],
               format(r["delta_rent_year1_aud"], ",.0f"),
               format(r["naive_rate_x_delta_aud"], ",.0f"),
               "n/a" if i["developer_project_irr_pct"] is None else "%.1f" % i["developer_project_irr_pct"],
               "n/a" if i["equity_irr_pct"] is None else "%.1f" % i["equity_irr_pct"],
               c["inc_breakeven_ppa_per_kwh"], c["inc_headroom_c_per_kwh"],
               format(c["inc_net_at_ppa_aud"], ",.0f")))
    s = payload["summary"]
    say("")
    say("largest increment clearing the %.0f%% equity hurdle : %s"
        % (hurdle, s["max_delta_equity_irr_above_floor"] or "none"))
    say("largest increment the customer accepts incrementally: %s"
        % (s["max_delta_customer_inc_positive"] or "NONE - 29c exceeds the marginal value at every size"))
    say("whole-site customer test passes at every size        : %s"
        % s["all_customer_whole_site_passes"])
    say("")
    say("CUSTOMER, whole-of-array (existing %.0f kWp + %.0f kWh included):"
        % (meta["existing_kwp"], meta["existing_bess_kwh"]))
    say("%6s %12s %12s %11s %12s %10s %9s %11s"
        % ("dkWp", "no-system", "grid bill", "PPA MWh", "PPA cost", "total", "saving", "vs bill"))
    for w in woa:
        say("%6.0f %12s %12s %11.1f %12s %10s %9s %10.1f%%"
            % (w["delta_kw"], format(w["baseline_cost_aud"], ",.0f"),
               format(w["grid_bill_aud"], ",.0f"), w["ppa_volume_kwh"] / 1000.0,
               format(w["ppa_cost_aud"], ",.0f"), format(w["total_cost_aud"], ",.0f"),
               format(w["saving_vs_no_system_aud"], ",.0f"), w["bill_change_pct"]))
    say("  status quo breakeven $%.4f/kWh; a %.0f%% bill saving would need $%.4f/kWh"
        % (woa[0]["breakeven_ppa_per_kwh"], woa[0]["target_saving_pct"],
           woa[0]["ppa_for_target_saving_per_kwh"]))
    say("")
    say("absorption range %.1f%%-%.1f%%; any below the %.0f%% floor: %s"
        % (s["absorption_range_pct"][0], s["absorption_range_pct"][1],
           ABSORPTION_FLOOR_PCT, s["any_below_absorption_floor"]))
    say("")
    say("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
