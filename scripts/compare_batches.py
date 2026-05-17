"""Compare two batch_outputs runs cell-by-cell.

Pairs projects by NMI (extracted from directory name) and compares
annual_summary.csv rows on (solar_dc_kw, bess_kwh). Flags:

- Configs missing from one run (e.g. coarse-refine skipped them)
- NPV / IRR sign flips
- Large relative deltas (>10 % default) on npv/irr/savings/ircr
- Internal sanity violations in the NEW run only:
    * IRCR with BESS > IRCR baseline (BESS should not WORSEN IRCR)
    * renewable_pct < 0 or > 100
    * savings_year1 > baseline_cost_year1
    * payback < 0
    * NPV positive with IRR == None
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pandas as pd

REL_TOL = 0.10  # flag deltas above 10 %


def _nmi(dirname: str) -> str | None:
    m = re.search(r"(\d{10})", dirname)
    return m.group(1) if m else None


def _load_summary(project_dir: Path) -> pd.DataFrame | None:
    csv = project_dir / "annual_summary.csv"
    if not csv.exists():
        return None
    return pd.read_csv(csv)


def _index_projects(batch_dir: Path) -> dict[str, Path]:
    """Map NMI -> project directory inside a batch_outputs/<batch>/ dir."""
    out: dict[str, Path] = {}
    for p in sorted(batch_dir.iterdir()):
        if not p.is_dir():
            continue
        nmi = _nmi(p.name)
        if nmi:
            out[nmi] = p
    return out


def _rel_delta(a: float, b: float) -> float:
    if pd.isna(a) or pd.isna(b):
        return float("nan")
    denom = max(abs(a), abs(b), 1e-9)
    return abs(a - b) / denom


def compare(old: Path, new: Path) -> None:
    old_idx = _index_projects(old)
    new_idx = _index_projects(new)
    common = sorted(set(old_idx) & set(new_idx))
    print(f"Old batch:  {old.name}")
    print(f"New batch:  {new.name}")
    print(f"Projects in common: {len(common)} "
          f"(old-only: {len(set(old_idx) - set(common))}, "
          f"new-only: {len(set(new_idx) - set(common))})")
    print()

    metrics = ["npv_aud", "irr_pct", "savings_year1_aud",
               "ircr_capacity_mw", "renewable_pct_year1", "payback_years"]
    big_deltas: list[dict] = []
    sanity_violations: list[dict] = []

    for nmi in common:
        df_old = _load_summary(old_idx[nmi])
        df_new = _load_summary(new_idx[nmi])
        if df_old is None or df_new is None:
            print(f"[!] {nmi}: missing annual_summary.csv in one batch")
            continue

        df_old = df_old.set_index("config_id")
        df_new = df_new.set_index("config_id")
        common_cells = sorted(set(df_old.index) & set(df_new.index))
        old_only = set(df_old.index) - set(common_cells)
        new_only = set(df_new.index) - set(common_cells)
        if old_only or new_only:
            print(f"[i] {nmi}: cells differ — old-only {sorted(old_only)} "
                  f"new-only {sorted(new_only)}")

        # Sanity within NEW only
        baseline_ircr = float(df_new.loc["s0_b0", "ircr_capacity_mw"]) if "s0_b0" in df_new.index else float("nan")
        for cell, row in df_new.iterrows():
            sav = row.get("savings_year1_aud", 0.0)
            base = row.get("baseline_cost_year1_aud", float("inf"))
            ircr = row.get("ircr_capacity_mw", float("nan"))
            ren = row.get("renewable_pct_year1", 0.0)
            payback = row.get("payback_years", None)
            npv = row.get("npv_aud", float("nan"))
            irr = row.get("irr_pct", None)
            issues = []
            if not pd.isna(ircr) and not pd.isna(baseline_ircr):
                if ircr > baseline_ircr + 1e-9:
                    issues.append(f"IRCR with system {ircr:.4f} > baseline {baseline_ircr:.4f}")
            if pd.notna(ren) and (ren < -1e-6 or ren > 100.0 + 1e-6):
                issues.append(f"renewable_pct out of [0,100]: {ren}")
            if pd.notna(sav) and pd.notna(base) and sav > base + 1.0:
                issues.append(f"savings {sav} > baseline_cost {base}")
            if pd.notna(payback) and float(payback) < 0:
                issues.append(f"payback negative: {payback}")
            if pd.notna(npv) and npv > 1.0 and (pd.isna(irr) or irr == ""):
                issues.append(f"NPV positive ({npv}) but IRR missing")
            if issues:
                sanity_violations.append({
                    "nmi": nmi, "cell": cell, "issues": issues,
                })

        # Cell-by-cell delta vs OLD
        for cell in common_cells:
            for m in metrics:
                if m not in df_old.columns or m not in df_new.columns:
                    continue
                a = pd.to_numeric(df_old.loc[cell, m], errors="coerce")
                b = pd.to_numeric(df_new.loc[cell, m], errors="coerce")
                if pd.isna(a) and pd.isna(b):
                    continue
                # Sign flip is a big deal
                if pd.notna(a) and pd.notna(b) and (a > 0) != (b > 0) and abs(a - b) > 100:
                    big_deltas.append({
                        "nmi": nmi, "cell": cell, "metric": m,
                        "old": float(a), "new": float(b),
                        "rel": _rel_delta(a, b), "kind": "SIGN_FLIP",
                    })
                    continue
                rd = _rel_delta(a, b)
                if pd.notna(rd) and rd > REL_TOL and abs(a - b) > 50:
                    big_deltas.append({
                        "nmi": nmi, "cell": cell, "metric": m,
                        "old": float(a), "new": float(b),
                        "rel": rd, "kind": "REL_DELTA",
                    })

    print("=" * 80)
    print(f"Sanity violations in NEW run: {len(sanity_violations)}")
    for v in sanity_violations[:30]:
        print(f"  {v['nmi']} {v['cell']}: {'; '.join(v['issues'])}")
    if len(sanity_violations) > 30:
        print(f"  ... and {len(sanity_violations) - 30} more")
    print()
    print(f"Cell-level deltas vs OLD beyond {REL_TOL*100:.0f}% (abs > 50): {len(big_deltas)}")
    # Group by metric for a quick scan
    by_metric: dict[str, list[dict]] = {}
    for d in big_deltas:
        by_metric.setdefault(d["metric"], []).append(d)
    for m, lst in by_metric.items():
        print(f"  [{m}]: {len(lst)} cells affected")
        worst = sorted(lst, key=lambda d: -d["rel"])[:5]
        for d in worst:
            print(f"    {d['nmi']} {d['cell']}: "
                  f"old={d['old']:.4f} new={d['new']:.4f} ({d['kind']}, rel={d['rel']:.1%})")


def main() -> None:
    if len(sys.argv) != 3:
        print("usage: compare_batches.py <old_batch_dir> <new_batch_dir>")
        sys.exit(1)
    compare(Path(sys.argv[1]).resolve(), Path(sys.argv[2]).resolve())


if __name__ == "__main__":
    main()
