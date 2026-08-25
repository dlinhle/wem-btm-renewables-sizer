"""Find the renewable-cliff curve for a 500 kW flat load.

Sweeps the sizing problem at a grid of (grid_import_cost_multiplier,
capex_bess_per_kwh) values. For each scenario, parses annual_summary.csv,
identifies the highest-renewable NPV-positive cell (the "cliff"), and
reports the curve so we can interpolate to find what stress / capex
reduction is needed to reach 70% and 80% renewable penetration.

Usage:
    python scripts/flat500_cliff_search.py
"""
from __future__ import annotations

import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Optional

import pandas as pd


LOAD_PATH = Path("inputs/synthetic_flat_500kw.csv")
# Wide grid — flat load needs big solar + huge BESS to reach 70-80% renewable.
SWEEP_SOLAR = "0 5000 500"   # 11 cells, up to 10x peak demand
SWEEP_BESS = "0 20000 2000"  # 11 cells, ~40 hours of storage at peak load
OUT_ROOT = Path("outputs/flat500_search_lp")
LOG_DIR = OUT_ROOT / "logs"
DISPATCH = "lp"


# Scenarios — two lever sweeps holding the other lever fixed.
GRID_MULT_GRID = [1.0, 1.1, 1.2, 1.3, 1.5, 1.75, 2.0, 2.5]
BESS_CAPEX_GRID = [500, 400, 300, 200, 100, 50, 25]


def _run_one(name: str, grid_mult: float, bess_capex: Optional[float]) -> dict:
    out_dir = OUT_ROOT / name
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    log_path = LOG_DIR / f"{name}.log"
    cmd = [
        sys.executable, "-m", "wem_solar_bess_optimiser.cli", "size",
        "--load", str(LOAD_PATH),
        "--solar-kw-range", *SWEEP_SOLAR.split(),
        "--bess-kwh-range", *SWEEP_BESS.split(),
        "--output-dir", str(out_dir),
        "--workers", "4",
        "--project-life-years", "20",
        "--dispatch", DISPATCH,
        "--grid-import-cost-multiplier", f"{grid_mult:.4f}",
    ]
    if bess_capex is not None:
        cmd += ["--capex-bess-per-kwh", f"{bess_capex:.2f}"]
    print(f"\n[run] {name}  grid_mult={grid_mult}  bess_capex={bess_capex}")
    t0 = time.time()
    with log_path.open("w", encoding="utf-8") as f:
        rc = subprocess.call(cmd, stdout=f, stderr=subprocess.STDOUT,
                             env={**__import__("os").environ, "PYTHONIOENCODING": "utf-8"})
    dt = time.time() - t0
    if rc != 0:
        print(f"  FAILED rc={rc} in {dt:.1f}s — see {log_path}")
        return {"name": name, "grid_mult": grid_mult, "bess_capex": bess_capex,
                "rc": rc, "wallclock_s": dt}
    summary = _analyse(out_dir)
    summary.update({
        "name": name, "grid_mult": grid_mult, "bess_capex": bess_capex,
        "rc": 0, "wallclock_s": dt,
    })
    print(
        f"  done in {dt:.0f}s — cliff renew "
        f"{summary.get('cliff_renewable_pct')} % "
        f"at {summary.get('cliff_solar_kw')}/"
        f"{summary.get('cliff_bess_kwh')} kWh "
        f"(NPV ${summary.get('cliff_npv_aud'):,.0f})"
    )
    return summary


def _analyse(out_dir: Path) -> dict:
    csv = out_dir / "annual_summary.csv"
    df = pd.read_csv(csv)
    sized = df[~((df["solar_dc_kw"] < 1) & (df["bess_kwh"] < 1))].copy()
    pos = sized[sized["npv_aud"] > 0].copy()
    if pos.empty:
        return {
            "any_feasible": False, "cliff_renewable_pct": None,
            "cliff_npv_aud": None, "cliff_solar_kw": None,
            "cliff_bess_kwh": None, "cliff_irr_pct": None,
            "best_npv_aud": float(sized["npv_aud"].max()),
            "best_renewable_pct": (
                float(sized[sized["npv_aud"] == sized["npv_aud"].max()]
                      ["renewable_pct_year1"].iloc[0])
            ),
        }
    cliff = pos.sort_values("renewable_pct_year1", ascending=False).iloc[0]
    return {
        "any_feasible": True,
        "cliff_renewable_pct": float(cliff["renewable_pct_year1"]),
        "cliff_npv_aud": float(cliff["npv_aud"]),
        "cliff_solar_kw": float(cliff["solar_dc_kw"]),
        "cliff_bess_kwh": float(cliff["bess_kwh"]),
        "cliff_irr_pct": (
            float(cliff["irr_pct"]) if pd.notna(cliff["irr_pct"]) else None
        ),
        "cliff_payback_yr": (
            float(cliff["payback_years"])
            if pd.notna(cliff["payback_years"]) else None
        ),
        "cliff_capex_aud": float(cliff["capex_aud"]),
        "cliff_savings_y1_aud": float(cliff["savings_year1_aud"]),
        "best_npv_aud": float(sized["npv_aud"].max()),
        "best_renewable_pct": float(
            sized[sized["npv_aud"] == sized["npv_aud"].max()]
            ["renewable_pct_year1"].iloc[0]
        ),
    }


def main() -> int:
    OUT_ROOT.mkdir(parents=True, exist_ok=True)
    results: list[dict] = []
    # Lever A: vary grid_import_cost_multiplier at default BESS capex.
    for m in GRID_MULT_GRID:
        results.append(_run_one(f"grid_mult_{m:.2f}", grid_mult=m, bess_capex=None))
    # Lever B: vary BESS capex at base-case grid.
    for c in BESS_CAPEX_GRID:
        results.append(_run_one(f"bess_capex_{int(c)}", grid_mult=1.0, bess_capex=float(c)))
    out = OUT_ROOT / "results.json"
    out.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")
    print(f"\nWrote {out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
