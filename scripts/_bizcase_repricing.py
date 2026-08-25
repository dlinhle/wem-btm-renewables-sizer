"""Re-price a saved ``_bizcase.json`` entry to a different PPA price.

Shared by the business-case generators so the 20-year doc and the shorter-terms
doc can be rebuilt at any equity-IRR target without re-running the sizer.

This is exact, not an approximation. Of everything the run saved, only PPA
revenue depends on the price, and it depends linearly:

    rev[y] = price * (1 + esc)**y * renewable_kwh[y]

Opex, asset-management fee, rooftop rent, sinking fund, battery replacement and
debt service are all price-independent, so scaling ``rev`` by the price ratio and
pushing the delta through ``inv``, ``eq`` and ``cum_eq`` reproduces exactly the
series the optimiser would have written at that price. ``selftest()`` asserts
this by re-pricing each entry to its own published price and comparing every
numeric leaf against the run.

Metric definitions mirror ``optimiser/developer.py``:
    year-1 equity yield   = eq[1] / equity contribution
    avg-life equity yield = mean(eq[1:]) / equity contribution
    equity payback        = linear interpolation of the cum-equity zero crossing
"""
from __future__ import annotations

import copy
import json
from pathlib import Path

import numpy_financial as npf

REPO = Path(__file__).resolve().parents[1]
BIZCASE = REPO / "batch_outputs" / "_bizcase.json"
DISCOUNT = 0.105


def load(path: Path | None = None) -> dict:
    return json.load(open(path or BIZCASE))


def _payback(cum_eq: list[float]) -> float | None:
    for y in range(1, len(cum_eq)):
        if cum_eq[y - 1] < 0 <= cum_eq[y]:
            prev = cum_eq[y - 1]
            return (y - 1) + (-prev) / (cum_eq[y] - prev)
    return None


def reprice(entry: dict, price: float) -> dict:
    """Return a copy of ``entry`` as if the PPA had been priced at ``price``."""
    out = copy.deepcopy(entry)
    s, k, dv = out["series"], out["kpi"], out["derived"]

    scale = price / entry["tgt"]
    delta = [r * (scale - 1.0) for r in entry["series"]["rev"]]

    s["rev"] = [r * scale for r in entry["series"]["rev"]]
    s["inv"] = [entry["series"]["inv"][0]] + [
        v + delta[y] for y, v in enumerate(entry["series"]["inv"][1:])
    ]
    s["eq"] = [entry["series"]["eq"][0]] + [
        v + delta[y] for y, v in enumerate(entry["series"]["eq"][1:])
    ]
    cum = [s["eq"][0]]
    for v in s["eq"][1:]:
        cum.append(cum[-1] + v)
    s["cum_eq"] = cum

    eq, inv = s["eq"], s["inv"]
    equity = k["equity_aud"]
    dist = eq[1:]
    # summary.baseline_cost_year1_aud is a 1-dp rounded string; recover the
    # baseline the run actually divided by so the percentage stays consistent.
    base_kpi = entry["kpi"]
    baseline = (
        base_kpi["year1_customer_savings_aud"] / base_kpi["pct_reduction_total_elec_cost"]
        if base_kpi["pct_reduction_total_elec_cost"]
        else float(out["summary"]["baseline_cost_year1_aud"])
    )

    out["tgt"] = price
    k["ppa_price_per_kwh"] = price
    k["equity_irr_pct"] = float(npf.irr(eq)) * 100.0
    k["investor_project_irr_pct"] = float(npf.irr(inv)) * 100.0
    k["year1_equity_yield_pct"] = 100.0 * dist[0] / equity
    k["avg_life_equity_yield_pct"] = 100.0 * (sum(dist) / len(dist)) / equity
    # Savings are net of the PPA the customer pays, so they move against revenue.
    k["year1_customer_savings_aud"] = entry["kpi"]["year1_customer_savings_aud"] - delta[0]
    k["pct_reduction_total_elec_cost"] = k["year1_customer_savings_aud"] / baseline

    dv["npv_eq_105"] = float(npf.npv(DISCOUNT, eq))
    dv["irr_eq"] = k["equity_irr_pct"]
    dv["irr_inv"] = k["investor_project_irr_pct"]
    dv["sum_rev"] = sum(s["rev"])
    dv["sum_eq"] = sum(eq)
    dv["sum_inv"] = sum(inv)
    dv["equity_payback_yr"] = _payback(cum)
    return out


def equity_irr_at(entry: dict, price: float) -> float:
    return reprice(entry, price)["kpi"]["equity_irr_pct"]


def solve_price(entry: dict, target_pct: float, lo: float = 1e-4, hi: float = 5.0,
                iters: int = 200) -> float:
    """Bisect the PPA price giving ``target_pct`` equity IRR (monotone in price)."""
    for _ in range(iters):
        mid = 0.5 * (lo + hi)
        irr = equity_irr_at(entry, mid)
        if irr is None or irr < target_pct:
            lo = mid
        else:
            hi = mid
        if hi - lo < 1e-12:
            break
    return hi


def repriced_to_target(data: dict, target_pct: float | None) -> dict:
    """Re-price every config in ``data`` to a common equity-IRR target.

    ``None`` returns the data untouched, i.e. the published fixed prices.
    """
    if target_pct is None:
        return data
    return {cid: reprice(e, solve_price(e, target_pct)) for cid, e in data.items()}


def selftest(data: dict | None = None, tol: float = 1e-6) -> None:
    """Re-pricing an entry to its own price must reproduce the run exactly."""
    data = data or load()
    for cid, entry in data.items():
        again = reprice(entry, entry["tgt"])
        for section in ("series", "kpi", "derived"):
            for key, want in entry[section].items():
                got = again[section][key]
                if isinstance(want, list):
                    bad = [
                        (i, a, b) for i, (a, b) in enumerate(zip(want, got))
                        if abs(a - b) > tol
                    ]
                    assert not bad, f"{cid}.{section}.{key}: {bad[:3]}"
                elif isinstance(want, (int, float)):
                    assert abs(want - got) <= tol, f"{cid}.{section}.{key}: {want} != {got}"


if __name__ == "__main__":
    d = load()
    selftest(d)
    print("selftest OK - repricing to the published price reproduces the run")
    for target in (14.0,):
        for cid, entry in d.items():
            p = solve_price(entry, target)
            r = reprice(entry, p)
            print(
                f"  {cid}: ${p:.5f}/kWh -> equity IRR {r['kpi']['equity_irr_pct']:.4f}%  "
                f"yr-1 yield {r['kpi']['year1_equity_yield_pct']:.2f}%  "
                f"avg-life yield {r['kpi']['avg_life_equity_yield_pct']:.2f}%"
            )
