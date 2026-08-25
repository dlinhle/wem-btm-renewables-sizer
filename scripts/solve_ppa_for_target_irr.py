"""Re-solve the site PPA price for a target developer equity IRR.

The July business case fixed the PPA price ($0.1900 Option A, $0.2450 Option B)
and reported the resulting equity IRR (~15.1% on the 20-year term). This inverts
that: given a target equity IRR, bisect the year-1 PPA price that hits it, for
each option and PPA term, and report the equity yields alongside.

The cashflow reconstruction is not re-implemented here — it is loaded from
``gen_developer_business_case_short_terms.py`` (same ``build_series`` /
``solve_price`` used to price the 10- and 15-year terms), so this script cannot
drift from the published business case. That module builds and writes an HTML
file at import, so only its model prefix (everything above the build section) is
executed.

Yield definitions mirror ``optimiser/developer.py``:
    year-1 equity yield  = eq_cf[1] / equity contribution
    avg-life equity yield = mean(eq_cf[1:]) / equity contribution

Usage:
    python scripts/solve_ppa_for_target_irr.py [--target 14.0] [--terms 20 15 10]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import numpy_financial as npf

from _site_profile import SITE

REPO = Path(__file__).resolve().parents[1]
SRC = REPO / "scripts" / "gen_developer_business_case_short_terms.py"
BUILD_MARKER = "# Build + validate"

OPTIONS = {
    "s100_b0": "Option A - 100 kW solar",
    "s100_b50": "Option B - 100 kW solar + 50 kWh / 25 kW BESS",
}


def load_model():
    """Exec the short-terms model prefix (no HTML build, no file writes)."""
    text = SRC.read_text(encoding="utf-8")
    idx = text.index(BUILD_MARKER)
    prefix = text[:idx].rsplit("# --", 1)[0]  # drop the dangling banner comment
    ns: dict = {"__file__": str(SRC), "__name__": "_short_terms_model"}
    exec(compile(prefix, str(SRC), "exec"), ns)
    return ns


def solve(model, cid, target_pct, n):
    k = model["kpis"](cid, n, target_pct)
    ser = k["ser"]
    eq = ser["eq"]
    equity = ser["equity"]
    dist = eq[1:]
    return {
        "price": k["price"],
        "term": n,
        "equity_irr_pct": k["equity_irr"],
        "project_irr_pct": k["project_irr"],
        "equity_aud": equity,
        "year1_equity_cf_aud": dist[0],
        "year1_equity_yield_pct": 100.0 * dist[0] / equity,
        "avg_life_equity_yield_pct": 100.0 * (sum(dist) / len(dist)) / equity,
        "avg_annual_distribution_aud": sum(dist) / len(dist),
        "payback_years": k["payback"],
        "moic": k["moic"],
        "npv_equity_aud": k["npv_eq"],
        "year1_customer_savings_gross_aud": k["gross"],
        "year1_customer_savings_net_aud": k["net"],
        "year1_savings_pct_of_bill": k["net_pct"],
        "discount_vs_grid_pct": k["disc_vs_grid"],
    }


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--target", type=float, default=14.0, help="target equity IRR %%")
    ap.add_argument("--terms", type=int, nargs="+", default=[20, 15, 10])
    ap.add_argument("--json", type=Path, default=None, help="also write results as JSON")
    args = ap.parse_args()

    model = load_model()
    data = model["DATA"]

    # Sanity: the reconstruction must reproduce the published 20-year run.
    print(f"Reconstruction check vs run {SITE.run_id}")
    for cid in OPTIONS:
        base_irr = data[cid]["kpi"]["equity_irr_pct"]
        chk = solve(model, cid, base_irr, 20)
        print(
            f"  {cid}: solved ${chk['price']:.4f}/kWh at {base_irr:.3f}% "
            f"vs published ${data[cid]['tgt']:.4f}/kWh "
            f"(delta {10000 * (chk['price'] - data[cid]['tgt']):+.3f} c/kWh)"
        )

    out = {}
    for cid, label in OPTIONS.items():
        base_irr = data[cid]["kpi"]["equity_irr_pct"]
        print(
            f"\n{label}  -  target {args.target:.2f}% equity IRR "
            f"(published case held {base_irr:.2f}%)"
        )
        print(
            f"  {'Term':>5} {'PPA yr1':>10} {'vs base':>9} {'Equity IRR':>11} "
            f"{'Yr-1 yield':>11} {'Avg yield':>10} {'Yr-1 cash':>11} {'Payback':>8} "
            f"{'Cust save yr1':>14}"
        )
        out[cid] = {}
        for n in args.terms:
            r = solve(model, cid, args.target, n)
            # Same term at the published IRR, so the price move is term-for-term.
            r["base_irr_price"] = model["solve_price"](cid, base_irr, n)
            out[cid][n] = r
            pb = f"{r['payback_years']:.1f}y" if r["payback_years"] else "n/a"
            print(
                f"  {n:>4}y ${r['price']:>9.4f} "
                f"{100 * (r['price'] - r['base_irr_price']):>+8.2f}c "
                f"{r['equity_irr_pct']:>10.2f}% {r['year1_equity_yield_pct']:>10.2f}% "
                f"{r['avg_life_equity_yield_pct']:>9.2f}% "
                f"${r['year1_equity_cf_aud']:>10,.0f} {pb:>8} "
                f"${r['year1_customer_savings_net_aud']:>13,.0f}"
            )

    if args.json:
        args.json.write_text(json.dumps(out, indent=1), encoding="utf-8")
        print(f"\nwrote {args.json}")


if __name__ == "__main__":
    main()
