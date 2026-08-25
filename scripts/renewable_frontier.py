"""Per-project: the renewable-frontier config — highest renewable_pct where NPV>0.

For each project, find the cell with the **highest renewable_pct_year1**
that still has **NPV > 0**. Also report the next-higher-renewable cell (if
any) so we can see whether the pick is truly marginal (next cell up is
NPV-negative) or constrained by the swept grid edge (no cell with higher
renewable was explored — in which case extending the sweep might find an
even higher renewable share that's still NPV-positive).

Usage:
    python scripts/renewable_frontier.py <batch_dir>
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd


def _label_for_dir(d: Path) -> str:
    parts = d.name.split("_", 1)
    return parts[1] if len(parts) > 1 else d.name


def _scan(batch_dir: Path) -> pd.DataFrame:
    rows: list[dict] = []
    for proj_dir in sorted(p for p in batch_dir.iterdir() if p.is_dir()):
        csv = proj_dir / "annual_summary.csv"
        if not csv.exists():
            continue
        df = pd.read_csv(csv)
        sized = df[~((df["solar_dc_kw"] < 1) & (df["bess_kwh"] < 1))].copy()
        sized = sized.sort_values(
            "renewable_pct_year1", ascending=False
        ).reset_index(drop=True)
        pos = sized[sized["npv_aud"] > 0]
        if pos.empty:
            rows.append({"project": _label_for_dir(proj_dir), "any_feasible": False})
            continue
        # The highest-renewable cell that's still NPV-positive.
        chosen_idx = pos.index[0]
        chosen = sized.loc[chosen_idx]
        # Was there a cell with HIGHER renewable % in the sweep?
        # If yes — what's its NPV (and is it negative)? If no — pick is at
        # the swept-grid edge, so extending the sweep MIGHT find more.
        if chosen_idx == 0:
            # No higher-renewable cell explored; pick is at the renewable edge
            # of the swept grid.
            next_renew_pct = None
            next_npv = None
            boundary = "grid-edge"
        else:
            next_row = sized.loc[chosen_idx - 1]
            next_renew_pct = float(next_row["renewable_pct_year1"])
            next_npv = float(next_row["npv_aud"])
            boundary = "true-marginal" if next_npv < 0 else "tied/near"
        rows.append({
            "project": _label_for_dir(proj_dir),
            "any_feasible": True,
            "solar_kw": float(chosen["solar_dc_kw"]),
            "bess_kwh": float(chosen["bess_kwh"]),
            "tariff": chosen["tariff"],
            "renewable_pct": float(chosen["renewable_pct_year1"]),
            "npv_aud": float(chosen["npv_aud"]),
            "irr_pct": (
                float(chosen["irr_pct"]) if pd.notna(chosen["irr_pct"]) else None
            ),
            "payback_yr": (
                float(chosen["payback_years"])
                if pd.notna(chosen["payback_years"]) else None
            ),
            "savings_y1": float(chosen["savings_year1_aud"]),
            "capex_aud": float(chosen["capex_aud"]),
            "grid_import_mwh": float(chosen["grid_import_mwh"]),
            "next_renewable_pct": next_renew_pct,
            "next_npv_aud": next_npv,
            "boundary": boundary,
        })
    return pd.DataFrame(rows)


def _fm(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"${v:,.0f}"


def _fp(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:.1f}%"


def _fi(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:,.0f}"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    batch = Path(sys.argv[1])
    if not batch.is_dir():
        print(f"Not a directory: {batch}", file=sys.stderr)
        return 2
    df = _scan(batch)
    print(f"\n=== Renewable frontier (highest renewable % where NPV>0) — {batch.name} ===\n")
    print(
        f"{'Project':<50} | "
        f"{'Pick (solar/BESS)':<22} | "
        f"{'Renew %':>8} | "
        f"{'NPV':>10} | "
        f"{'IRR':>6} | "
        f"{'Pay':>5} | "
        f"{'Margin':<14} | "
        f"{'Next-renew %':>12} | "
        f"{'Next NPV':>11}"
    )
    print("-" * 175)
    df = df.sort_values("renewable_pct", ascending=False, na_position="last")
    for _, r in df.iterrows():
        if not r.get("any_feasible", False):
            print(
                f"{r['project'][:50]:<50} | "
                f"{'(no NPV-positive config)':<22} | "
                f"{'n/a':>8} | {'n/a':>10} | {'n/a':>6} | {'n/a':>5} | "
                f"{'n/a':<14} | {'n/a':>12} | {'n/a':>11}"
            )
            continue
        size = f"{_fi(r['solar_kw'])} kW / {_fi(r['bess_kwh'])} kWh"
        boundary_label = {
            "true-marginal": "NPV-cliff",
            "grid-edge": "sweep-edge",
            "tied/near": "tied",
        }.get(r["boundary"], r["boundary"])
        print(
            f"{r['project'][:50]:<50} | "
            f"{size:<22} | "
            f"{_fp(r['renewable_pct']):>8} | "
            f"{_fm(r['npv_aud']):>10} | "
            f"{_fp(r['irr_pct']):>6} | "
            f"{r['payback_yr']:>4.1f}y | "
            f"{boundary_label:<14} | "
            f"{_fp(r['next_renewable_pct']):>12} | "
            f"{_fm(r['next_npv_aud']):>11}"
        )
    print()
    # Quick categorisation footer.
    n_cliff = (df["boundary"] == "true-marginal").sum()
    n_edge = (df["boundary"] == "grid-edge").sum()
    n_none = (~df["any_feasible"]).sum()
    print(f"Summary: {int(n_cliff)} project(s) at true NPV cliff (next-larger system tips NPV negative),")
    print(f"         {int(n_edge)} project(s) at sweep-grid edge (extending --solar-kw-range / --bess-kwh-range may unlock more renewable %),")
    print(f"         {int(n_none)} project(s) with no economically feasible config.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
