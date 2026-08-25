"""Find the highest-renewable economically feasible config per project.

For each project in a batch_outputs/<batch>/ directory, scan its
annual_summary.csv and pick the row with the *highest renewable_pct_year1*
that still has NPV > 0 (the standard hurdle: project life is value-additive
at the discount rate). Report it alongside the unconstrained NPV-maximising
config for context.

Usage:
    python scripts/highest_feasible_renewable.py <batch_dir>
    python scripts/highest_feasible_renewable.py <batch_a> <batch_b>  # side by side
"""
from __future__ import annotations

import sys
from pathlib import Path

import pandas as pd


def _label_for_dir(d: Path) -> str:
    # Strip the timestamp prefix "20260524-151424_" -> the project name.
    name = d.name
    parts = name.split("_", 1)
    return parts[1] if len(parts) > 1 else name


def _scan_batch(batch_dir: Path) -> pd.DataFrame:
    rows: list[dict] = []
    project_dirs = sorted(p for p in batch_dir.iterdir() if p.is_dir())
    for pd_ in project_dirs:
        csv = pd_ / "annual_summary.csv"
        if not csv.exists():
            continue
        df = pd.read_csv(csv)
        # Drop the baseline (s0_b0) row from the renewable-max search — its
        # renewable_pct is 0 and NPV is 0 by construction.
        sized = df[~((df["solar_dc_kw"] < 1) & (df["bess_kwh"] < 1))].copy()
        if sized.empty:
            continue
        # NPV-maximising config (any renewable %).
        best_npv = sized.loc[sized["npv_aud"].idxmax()]
        # Highest renewable_pct among NPV>0 cells.
        feasible = sized[sized["npv_aud"] > 0].copy()
        if feasible.empty:
            highest = None
        else:
            highest = feasible.loc[feasible["renewable_pct_year1"].idxmax()]
        rows.append({
            "project": _label_for_dir(pd_),
            "best_npv_solar_kw": float(best_npv["solar_dc_kw"]),
            "best_npv_bess_kwh": float(best_npv["bess_kwh"]),
            "best_npv_renewable_pct": float(best_npv["renewable_pct_year1"]),
            "best_npv_aud": float(best_npv["npv_aud"]),
            "best_npv_irr_pct": (
                float(best_npv["irr_pct"]) if pd.notna(best_npv["irr_pct"]) else None
            ),
            "best_npv_payback_yr": (
                float(best_npv["payback_years"])
                if pd.notna(best_npv["payback_years"]) else None
            ),
            "max_feasible_renew_solar_kw": (
                float(highest["solar_dc_kw"]) if highest is not None else None
            ),
            "max_feasible_renew_bess_kwh": (
                float(highest["bess_kwh"]) if highest is not None else None
            ),
            "max_feasible_renew_pct": (
                float(highest["renewable_pct_year1"]) if highest is not None else None
            ),
            "max_feasible_renew_npv": (
                float(highest["npv_aud"]) if highest is not None else None
            ),
            "max_feasible_renew_irr_pct": (
                float(highest["irr_pct"])
                if highest is not None and pd.notna(highest["irr_pct"]) else None
            ),
            "max_feasible_renew_payback_yr": (
                float(highest["payback_years"])
                if highest is not None and pd.notna(highest["payback_years"]) else None
            ),
            "max_feasible_renew_grid_import_mwh": (
                float(highest["grid_import_mwh"]) if highest is not None else None
            ),
            "max_feasible_renew_savings_y1": (
                float(highest["savings_year1_aud"]) if highest is not None else None
            ),
            "max_feasible_renew_capex": (
                float(highest["capex_aud"]) if highest is not None else None
            ),
        })
    return pd.DataFrame(rows)


def _fmt_money(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"${v:,.0f}"


def _fmt_pct(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:.1f}%"


def _fmt_yr(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:.1f}"


def _fmt_int(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:,.0f}"


def _print_table(df: pd.DataFrame, label: str) -> None:
    print(f"\n=== {label} ===")
    print(
        f"{'Project':<50} | "
        f"{'Sized (highest-renew NPV>0)':<35} | "
        f"{'Renew %':>8} | "
        f"{'NPV':>10} | "
        f"{'IRR':>6} | "
        f"{'Pay':>5} | "
        f"{'Grid MWh':>9} | "
        f"{'Savings y1':>11} | "
        f"{'Capex':>10}"
    )
    print("-" * 175)
    df = df.sort_values("max_feasible_renew_pct", ascending=False, na_position="last")
    for _, r in df.iterrows():
        size_str = (
            f"{_fmt_int(r['max_feasible_renew_solar_kw'])} kW / "
            f"{_fmt_int(r['max_feasible_renew_bess_kwh'])} kWh"
        )
        if r["max_feasible_renew_pct"] is None or pd.isna(r["max_feasible_renew_pct"]):
            size_str = "(no NPV-positive config)"
        print(
            f"{r['project'][:50]:<50} | "
            f"{size_str:<35} | "
            f"{_fmt_pct(r['max_feasible_renew_pct']):>8} | "
            f"{_fmt_money(r['max_feasible_renew_npv']):>10} | "
            f"{_fmt_pct(r['max_feasible_renew_irr_pct']):>6} | "
            f"{_fmt_yr(r['max_feasible_renew_payback_yr']):>5} | "
            f"{_fmt_int(r['max_feasible_renew_grid_import_mwh']):>9} | "
            f"{_fmt_money(r['max_feasible_renew_savings_y1']):>11} | "
            f"{_fmt_money(r['max_feasible_renew_capex']):>10}"
        )


def _print_side_by_side(base: pd.DataFrame, stressed: pd.DataFrame, base_lbl: str, str_lbl: str) -> None:
    """Print a compact side-by-side table for the two batches."""
    df = base.merge(stressed, on="project", suffixes=("_base", "_str"))
    print(f"\n=== Side-by-side: {base_lbl}  vs  {str_lbl} ===\n")
    print(
        f"{'Project':<50} | "
        f"{'Base: size (renew%)':<28} | {'Base NPV':>11} | "
        f"{'Stress: size (renew%)':<28} | {'Stress NPV':>11}"
    )
    print("-" * 145)
    df = df.sort_values("max_feasible_renew_pct_str", ascending=False, na_position="last")
    for _, r in df.iterrows():
        def _size(suffix):
            s = r[f"max_feasible_renew_solar_kw_{suffix}"]
            b = r[f"max_feasible_renew_bess_kwh_{suffix}"]
            p = r[f"max_feasible_renew_pct_{suffix}"]
            if p is None or pd.isna(p):
                return "—"
            return f"{_fmt_int(s)}/{_fmt_int(b)} kWh ({_fmt_pct(p)})"

        print(
            f"{r['project'][:50]:<50} | "
            f"{_size('base'):<28} | "
            f"{_fmt_money(r['max_feasible_renew_npv_base']):>11} | "
            f"{_size('str'):<28} | "
            f"{_fmt_money(r['max_feasible_renew_npv_str']):>11}"
        )


def main() -> int:
    if len(sys.argv) < 2 or len(sys.argv) > 3:
        print(__doc__)
        return 2
    batches = [Path(p) for p in sys.argv[1:]]
    for b in batches:
        if not b.is_dir():
            print(f"Not a directory: {b}", file=sys.stderr)
            return 2
    frames = [_scan_batch(b) for b in batches]
    labels = [b.name for b in batches]
    for df, lbl in zip(frames, labels):
        _print_table(df, lbl)
    if len(frames) == 2:
        _print_side_by_side(frames[0], frames[1], labels[0], labels[1])
    return 0


if __name__ == "__main__":
    sys.exit(main())
