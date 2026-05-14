"""Step 4 acceptance — §7.2.5."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.utils.calendar_map import (
    build_calendar_map,
    day_type,
    remap_series,
)


def _one_year_index(start: str) -> pd.DatetimeIndex:
    return pd.date_range(start, periods=48 * 365, freq="30min")


def test_day_type_preserved():
    src = _one_year_index("2023-04-01")
    cmap = build_calendar_map(
        src,
        pd.Timestamp("2025-07-01"),
        pd.Timestamp("2026-07-01"),
    )
    # All target weekdays map to source weekdays; saturdays to saturdays; sundays to sundays.
    mismatch = (cmap["target_day_type"] != cmap["source_day_type"]).sum()
    assert mismatch == 0


def test_deterministic_rebuild():
    src = _one_year_index("2023-04-01")
    a = build_calendar_map(src, pd.Timestamp("2025-07-01"), pd.Timestamp("2026-07-01"))
    b = build_calendar_map(src, pd.Timestamp("2025-07-01"), pd.Timestamp("2026-07-01"))
    pd.testing.assert_frame_equal(a, b)


def test_day_offset_distribution():
    src = _one_year_index("2024-01-01")
    cmap = build_calendar_map(src, pd.Timestamp("2026-01-01"), pd.Timestamp("2027-01-01"))
    by_date = cmap.groupby(cmap.index.normalize())["day_offset_days"].first()
    median_off = by_date.median()
    p95_off = np.percentile(by_date.values, 95)
    assert median_off <= 4, f"median day_offset {median_off} > 4"
    assert p95_off <= 10, f"p95 day_offset {p95_off} > 10"


def test_target_public_holiday_maps_to_underlying_weekday():
    # ANZAC Day 2026 = Saturday 25 April, but Foundation Day 2026 falls on Mon 1 Jun.
    # Pick a known weekday holiday: 1 Jun 2026 (Mon).
    src = _one_year_index("2024-01-01")
    cmap = build_calendar_map(src, pd.Timestamp("2026-06-01"), pd.Timestamp("2026-06-02"))
    holiday_row = cmap.iloc[0]
    assert holiday_row["target_day_type"] == "weekday"
    assert holiday_row["source_day_type"] == "weekday"


def test_remap_series_roundtrip():
    src_idx = _one_year_index("2024-01-01")
    src = pd.Series(np.arange(len(src_idx), dtype=float), index=src_idx, name="kWh")
    cmap = build_calendar_map(src_idx, pd.Timestamp("2025-01-01"), pd.Timestamp("2026-01-01"))
    out = remap_series(src, cmap)
    assert len(out) == len(cmap)
    assert out.notna().all()
    # All output values come from the source.
    assert set(out.unique()).issubset(set(src.unique()))
