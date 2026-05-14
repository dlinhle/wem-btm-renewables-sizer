"""Generate a 12-month 30-min CSV time-series fixture."""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def make_csv(out: Path, start: str = "2025-07-01", months: int = 12, kwh_per_interval: float = 5.0) -> None:
    end = pd.Timestamp(start) + pd.DateOffset(months=months) - pd.Timedelta(minutes=30)
    idx = pd.date_range(start=start, end=end, freq="30min")
    # Realistic shape: weekday daytime ~10x weekend night.
    hours = idx.hour
    dow = idx.dayofweek
    base = np.full(len(idx), kwh_per_interval / 2.0)
    daytime = (hours >= 7) & (hours < 19)
    weekday = dow < 5
    base[daytime & weekday] *= 4.0
    base[(hours >= 18) & (hours < 21) & weekday] *= 1.5  # evening peak
    rng = np.random.default_rng(42)
    noise = rng.normal(1.0, 0.05, size=len(idx)).clip(0.5, 1.5)
    kwh = base * noise
    df = pd.DataFrame({"Interval_Start": idx, "kWh": kwh})
    df.to_csv(out, index=False)


if __name__ == "__main__":  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="sample_load_12mo.csv")
    ap.add_argument("--months", type=int, default=12)
    args = ap.parse_args()
    make_csv(Path(args.out), months=args.months)
    print(f"wrote {args.out} ({args.months} months)")
