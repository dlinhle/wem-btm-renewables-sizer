"""Generate the three prototypical C&I load profiles for the BTM BESS policy paper.

Archetypes (all normalised to a common ~500 kW 30-min peak, FY2027):
  * flat          — cold store: near-constant, summer-peaking refrigeration.
  * logistics     — weekday 07:00-17:00 operation on a small 24/7 base.
  * manufacturing — weekday 08:00-20:00 shift (reuses tests/fixtures/make_factory_500mwh.py).

Output: scripts/policy_paper/data/<name>_load.csv  (Interval_Start,kWh; 30-min)
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.io.timeseries import check_coverage  # noqa: E402

START = "2026-07-01"
MONTHS = 12
PEAK_KW = 500.0
OUT_DIR = Path(__file__).resolve().parent / "data"


def _index(start: str = START, months: int = MONTHS) -> pd.DatetimeIndex:
    end = pd.Timestamp(start) + pd.DateOffset(months=months) - pd.Timedelta(minutes=30)
    return pd.date_range(start=start, end=end, freq="30min")


def _normalise_peak(kwh: np.ndarray, peak_kw: float = PEAK_KW) -> np.ndarray:
    """Scale so the maximum 30-min demand equals peak_kw (kWh = kW / 2)."""
    return kwh * (peak_kw / 2.0) / kwh.max()


def make_flat_load(seed: int = 11) -> pd.DataFrame:
    """Cold store: constant refrigeration load, summer-peaking (compressor duty
    rises with ambient temperature), mild high-frequency noise."""
    idx = _index()
    rng = np.random.default_rng(seed)
    month = idx.month.to_numpy()
    # Seasonal: +8 % in January (peak ambient), -8 % in July.
    seasonal = 1.0 + 0.08 * np.cos(2.0 * np.pi * (month - 1) / 12.0)
    noise = rng.normal(1.0, 0.02, size=len(idx)).clip(0.92, 1.08)
    kwh = _normalise_peak(seasonal * noise)
    return pd.DataFrame({"Interval_Start": idx, "kWh": kwh})


def make_logistics_load(seed: int = 13) -> pd.DataFrame:
    """Logistics / distribution centre: weekday 07:00-17:00 operation with
    1-hour ramps, small 24/7 base (security, refrigerated dock, IT)."""
    idx = _index()
    rng = np.random.default_rng(seed)
    hours = idx.hour + idx.minute / 60.0
    dow = idx.dayofweek.to_numpy()
    month = idx.month.to_numpy()
    is_weekday = dow < 5
    in_shift = (hours >= 7.0) & (hours < 17.0) & is_weekday
    ramp_up = np.clip(hours - 7.0, 0.0, 1.0)
    ramp_down = np.clip(17.0 - hours, 0.0, 1.0)
    shape = np.where(in_shift, np.minimum(ramp_up, ramp_down), 0.0)
    base_frac = 0.12  # ~60 kW on a 500 kW peak
    seasonal = 1.0 + 0.05 * np.cos(2.0 * np.pi * (month - 1) / 12.0)  # summer HVAC
    noise = rng.normal(1.0, 0.03, size=len(idx)).clip(0.85, 1.15)
    raw = (base_frac + (1.0 - base_frac) * shape) * seasonal * noise
    kwh = _normalise_peak(raw)
    return pd.DataFrame({"Interval_Start": idx, "kWh": kwh})


def make_manufacturing_load() -> pd.DataFrame:
    """Manufacturing: reuse the repo's factory profile generator (08:00-20:00
    weekday shift, lunch dip, seasonal chillers) rescaled to the common peak."""
    fixture = REPO / "tests" / "fixtures" / "make_factory_500mwh.py"
    spec = importlib.util.spec_from_file_location("make_factory_500mwh", fixture)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    df = mod.make_factory_profile(start=START, months=MONTHS)
    df["kWh"] = _normalise_peak(df["kWh"].to_numpy())
    return df


LOADS = {
    "flat": make_flat_load,
    "logistics": make_logistics_load,
    "manufacturing": make_manufacturing_load,
}


def main() -> None:
    OUT_DIR.mkdir(parents=True, exist_ok=True)
    for name, fn in LOADS.items():
        df = fn()
        indexed = df.set_index("Interval_Start")
        check_coverage(indexed, min_months=12)
        out = OUT_DIR / f"{name}_load.csv"
        df.to_csv(out, index=False)
        kwh = df["kWh"]
        s = indexed["kWh"]
        peak_kw = kwh.max() * 2.0
        annual_mwh = kwh.sum() / 1000.0
        load_factor = annual_mwh * 1000.0 / (peak_kw * 8760.0)
        hot = s[(s.index.dayofweek < 5)
                & ((s.index.month == 12) | (s.index.month <= 3))
                & (s.index.hour >= 17) & (s.index.hour < 19)]
        print(
            f"{name:14s} rows={len(df)} peak={peak_kw:.0f} kW "
            f"annual={annual_mwh:.0f} MWh LF={load_factor:.2f} "
            f"hot-window mean={hot.mean() * 2:.0f} kW max={hot.max() * 2:.0f} kW"
        )


if __name__ == "__main__":
    main()
