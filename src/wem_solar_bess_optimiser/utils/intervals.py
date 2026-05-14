"""30-min alignment and FY/CY/Cap-year resolution helpers. SPEC §5A.1."""
from __future__ import annotations

import pandas as pd

from ..domain.types import CapYearRateSeries, CYRateSeries, FYRateSeries


def fy_end_for(t: pd.Timestamp) -> int:
    return int(t.year + 1) if t.month >= 7 else int(t.year)


def cy_for(t: pd.Timestamp) -> int:
    return int(t.year)


def cap_year_end_for(t: pd.Timestamp) -> int:
    return int(t.year + 1) if t.month >= 10 else int(t.year)


def resolve_rate(series: FYRateSeries | CYRateSeries | CapYearRateSeries, key: int) -> float:
    """Resolve a rate series at the given key.

    Symmetric escalation around the supplied table: keys above the latest
    forecast are escalated up at ``escalation_rate_pct``/year, keys below the
    earliest forecast are *de*-escalated by the same rate. Real-world load
    profiles routinely begin a few months before the YAML's base FY, so the
    pre-horizon case must not raise — we just project the price curve
    backwards using the same growth rate.
    """
    if isinstance(series, FYRateSeries):
        table = series.by_fy_end
    elif isinstance(series, CYRateSeries):
        table = series.by_cy
    elif isinstance(series, CapYearRateSeries):
        table = series.by_cap_year_end
    else:
        raise TypeError(f"Unknown rate series type: {type(series)!r}")
    if key in table:
        return float(table[key])
    if not table:
        raise ValueError("Rate series has no entries")
    min_k = min(table)
    max_k = max(table)
    esc = 1 + series.escalation_rate_pct / 100.0
    if key < min_k:
        # Back-escalate from the earliest forecast: years_back is negative.
        years_back = key - min_k
        return float(table[min_k]) * (esc ** years_back)
    years_beyond = key - max_k
    return float(table[max_k]) * (esc ** years_beyond)


def fy_end_series(index: pd.DatetimeIndex) -> pd.Series:
    return pd.Series([fy_end_for(t) for t in index], index=index, dtype="int64")


def cy_series(index: pd.DatetimeIndex) -> pd.Series:
    return pd.Series([cy_for(t) for t in index], index=index, dtype="int64")


def cap_year_end_series(index: pd.DatetimeIndex) -> pd.Series:
    return pd.Series([cap_year_end_for(t) for t in index], index=index, dtype="int64")
