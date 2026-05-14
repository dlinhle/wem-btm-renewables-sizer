"""Synthesize a 30-min interval load profile for a ~500 MWh/yr factory.

Shift: 08:00-20:00, Mon-Fri. Overnight + weekend baseload.
Output: tests/fixtures/factory_500mwh_load.csv
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy as np
import pandas as pd


def make_factory_profile(
    start: str = "2025-07-01",
    months: int = 12,
    annual_kwh_target: float = 500_000.0,
    shift_start_h: int = 8,
    shift_end_h: int = 20,
    peak_to_base_ratio: float = 4.0,
    seed: int = 7,
) -> pd.DataFrame:
    end = pd.Timestamp(start) + pd.DateOffset(months=months) - pd.Timedelta(minutes=30)
    idx = pd.date_range(start=start, end=end, freq="30min")
    rng = np.random.default_rng(seed)

    hours = idx.hour + idx.minute / 60.0
    dow = idx.dayofweek.to_numpy()
    month = idx.month.to_numpy()

    is_weekday = dow < 5
    in_shift = (hours >= shift_start_h) & (hours < shift_end_h) & is_weekday

    # Smooth ramp on the shift edges (1 hour each side) so the trapezoidal shape
    # is not a square wave — gentler on demand/IRCR calculations.
    ramp_up = np.clip(hours - shift_start_h, 0.0, 1.0)
    ramp_down = np.clip(shift_end_h - hours, 0.0, 1.0)
    shape = np.where(in_shift, np.minimum(ramp_up, ramp_down), 0.0)

    # Lunch dip: 12:00-13:00 drops to 70 % of peak.
    lunch = (hours >= 12.0) & (hours < 13.0) & in_shift
    shape = np.where(lunch, shape * 0.7, shape)

    # Seasonal modulation: summer (Dec-Feb in southern hemisphere) +10 % from
    # chillers/dust collection, winter -10 %.
    seasonal = 1.0 + 0.10 * np.cos(2.0 * np.pi * (month - 1) / 12.0)

    # Small deterministic noise (±3 %).
    noise = rng.normal(1.0, 0.03, size=len(idx)).clip(0.85, 1.15)

    # Baseload (HVAC, lighting, servers) — constant Pb, unscaled.
    base = np.ones(len(idx), dtype=float)
    # Production overlay — peak_to_base_ratio above base when at full shift.
    production = (peak_to_base_ratio - 1.0) * shape

    raw = (base + production) * seasonal * noise

    # Convert raw 30-min "rate" to kWh per interval and scale to annual target.
    kwh = raw  # placeholder units; scale next
    scale = annual_kwh_target / kwh.sum()
    kwh = kwh * scale

    return pd.DataFrame({"Interval_Start": idx, "kWh": kwh})


if __name__ == "__main__":  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument(
        "--out",
        default=str(Path(__file__).parent / "factory_500mwh_load.csv"),
    )
    ap.add_argument("--start", default="2025-07-01")
    ap.add_argument("--months", type=int, default=12)
    ap.add_argument("--annual-kwh", type=float, default=500_000.0)
    args = ap.parse_args()
    df = make_factory_profile(
        start=args.start, months=args.months, annual_kwh_target=args.annual_kwh
    )
    df.to_csv(args.out, index=False)
    total = df["kWh"].sum()
    print(f"wrote {args.out}: {len(df)} intervals, total = {total/1000:.1f} MWh")
