"""Find the LARGEST developer-feasible (PPA-viable) config per project.

For each project in a batch, scan annual_summary.csv and report the
dev_feasible cell with the largest solar kW (tie-break: largest BESS kWh,
then largest capex). Dev-feasible = the developer's PPA bracket exists,
i.e. there is some $/kWh between an equity-IRR floor and a customer-
savings cap.

Usage:
    python scripts/largest_dev_feasible.py <batch_dir>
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
        feasible = df[df["dev_feasible"] == True].copy()  # noqa: E712
        if feasible.empty:
            rows.append({"project": _label_for_dir(proj_dir), "n_feasible": 0})
            continue
        # Largest = highest solar kW, then BESS kWh, then capex.
        feasible = feasible.sort_values(
            ["solar_dc_kw", "bess_kwh", "capex_aud"],
            ascending=[False, False, False],
        )
        top = feasible.iloc[0]
        rows.append({
            "project": _label_for_dir(proj_dir),
            "n_feasible": int(len(feasible)),
            "solar_kw": float(top["solar_dc_kw"]),
            "bess_kwh": float(top["bess_kwh"]),
            "bess_kw": float(top["bess_kw"]),
            "tariff": top["tariff"],
            "renewable_pct": float(top["renewable_pct_year1"]),
            "capex_aud": float(top["capex_aud"]),
            "npv_aud": float(top["npv_aud"]),
            "irr_pct": (
                float(top["irr_pct"]) if pd.notna(top["irr_pct"]) else None
            ),
            "payback_yr": (
                float(top["payback_years"]) if pd.notna(top["payback_years"]) else None
            ),
            "ppa_min": (
                float(top["dev_ppa_min_per_kwh"])
                if pd.notna(top["dev_ppa_min_per_kwh"]) else None
            ),
            "ppa_max": (
                float(top["dev_ppa_max_per_kwh"])
                if pd.notna(top["dev_ppa_max_per_kwh"]) else None
            ),
            "grid_import_mwh": float(top["grid_import_mwh"]),
            "savings_y1": float(top["savings_year1_aud"]),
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


def _fmt_int(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:,.0f}"


def _fmt_yr(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"{v:.1f}"


def _fmt_ppa(v) -> str:
    if v is None or pd.isna(v):
        return "n/a"
    return f"${v:.4f}/kWh"


def main() -> int:
    if len(sys.argv) != 2:
        print(__doc__)
        return 2
    batch = Path(sys.argv[1])
    if not batch.is_dir():
        print(f"Not a directory: {batch}", file=sys.stderr)
        return 2
    df = _scan(batch)
    print(f"\n=== Largest developer-feasible system per project — {batch.name} ===\n")
    print(
        f"{'Project':<50} | "
        f"{'Largest dev-viable size':<22} | "
        f"{'Renew %':>8} | "
        f"{'NPV':>10} | "
        f"{'IRR':>6} | "
        f"{'PPA min':>11} | "
        f"{'PPA max':>11} | "
        f"{'# viable':>8}"
    )
    print("-" * 155)
    df = df.sort_values(
        ["solar_kw", "bess_kwh"], ascending=[False, False], na_position="last",
    )
    for _, r in df.iterrows():
        if "solar_kw" not in r or r.get("solar_kw") is None:
            size = "(no feasible config)"
        else:
            size = f"{_fmt_int(r['solar_kw'])} kW / {_fmt_int(r['bess_kwh'])} kWh"
        print(
            f"{r['project'][:50]:<50} | "
            f"{size:<22} | "
            f"{_fmt_pct(r.get('renewable_pct')):>8} | "
            f"{_fmt_money(r.get('npv_aud')):>10} | "
            f"{_fmt_pct(r.get('irr_pct')):>6} | "
            f"{_fmt_ppa(r.get('ppa_min')):>11} | "
            f"{_fmt_ppa(r.get('ppa_max')):>11} | "
            f"{int(r.get('n_feasible', 0)):>8}"
        )
    return 0


if __name__ == "__main__":
    sys.exit(main())
