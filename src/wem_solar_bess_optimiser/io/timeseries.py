"""Generic CSV time-series loader.

SPEC §3.2.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd


def load_csv(path: str | Path) -> pd.DataFrame:
    """Load a generic CSV with Interval_Start, kWh, optional kVArh columns."""
    df = pd.read_csv(path)
    cols = {c.lower(): c for c in df.columns}
    if "interval_start" not in cols:
        # try ISO-style 'timestamp'
        cands = [c for c in df.columns if "time" in c.lower() or "interval" in c.lower() or "date" in c.lower()]
        if not cands:
            raise ValueError("CSV missing Interval_Start column")
        df = df.rename(columns={cands[0]: "Interval_Start"})
    else:
        df = df.rename(columns={cols["interval_start"]: "Interval_Start"})
    if "kwh" not in {c.lower() for c in df.columns}:
        raise ValueError("CSV missing kWh column")
    for c in df.columns:
        if c.lower() == "kwh":
            df = df.rename(columns={c: "kWh"})
    df["Interval_Start"] = pd.to_datetime(df["Interval_Start"])
    df = df.set_index("Interval_Start").sort_index()
    if df.index.duplicated().any():
        raise ValueError("Duplicate timestamps in CSV — refusing to silently dedupe.")
    if not df.index.is_monotonic_increasing:
        raise ValueError("CSV timestamps must be monotonically increasing")
    return df[["kWh"] + (["kVArh"] if "kVArh" in df.columns else [])]


def check_coverage(df: pd.DataFrame, min_months: int = 12, max_gap_pct: float = 2.0) -> None:
    """Raise if df doesn't cover ≥12 contiguous months. SPEC §3.3."""
    if df.empty:
        raise ValueError("Empty load profile")
    span_days = (df.index.max() - df.index.min()).total_seconds() / 86400.0
    # Allow a 1-day grace on the trailing edge (datasets typically end at 23:30 of
    # the last day, so 12 months is span_days ≈ 364.98). Threshold = months × ~30.42.
    months = span_days / 30.4
    if months < min_months - 0.05:
        raise ValueError(
            f"Need at least {min_months} months of load data for sizing optimisation. "
            f"Got {months:.1f} months."
        )
    # Gap check at 30-min cadence.
    expected = pd.date_range(df.index.min(), df.index.max(), freq="30min")
    missing = len(expected) - len(df.index.intersection(expected))
    gap_pct = 100.0 * missing / max(1, len(expected))
    if gap_pct > max_gap_pct:
        raise ValueError(
            f"Profile has {gap_pct:.1f}% gaps (>{max_gap_pct:.1f}% tolerance). "
            "Resolve gaps before optimisation."
        )


def select_most_recent_12_months(df: pd.DataFrame) -> pd.DataFrame:
    """Select the most recent complete 12-month block. SPEC §3.3."""
    end = df.index.max()
    start = end - pd.DateOffset(months=12) + pd.Timedelta(minutes=30)
    return df.loc[start:end]
