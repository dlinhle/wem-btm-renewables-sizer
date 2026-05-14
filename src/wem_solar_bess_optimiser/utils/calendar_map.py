"""Deterministic weekday-preserving calendar map.

SPEC §7.2.
"""
from __future__ import annotations

import pandas as pd


def day_type(d: pd.Timestamp) -> str:
    """Classify a date as weekday / saturday / sunday."""
    dow = d.dayofweek
    if dow == 5:
        return "saturday"
    if dow == 6:
        return "sunday"
    return "weekday"


def _circular_doy_distance(a: int, b: int, year_len: int = 365) -> int:
    """Distance between two day-of-year values, wrapping at year end."""
    raw = abs(a - b)
    return min(raw, year_len - raw)


def build_calendar_map(
    source_index: pd.DatetimeIndex,
    target_start: pd.Timestamp,
    target_end: pd.Timestamp,
) -> pd.DataFrame:
    """Build a deterministic source→target mapping at 30-min cadence.

    See SPEC §7.2.2 for the algorithm. The returned DataFrame is indexed by
    every target 30-min interval inside ``[target_start, target_end)``.
    """
    target_start = pd.Timestamp(target_start)
    target_end = pd.Timestamp(target_end)
    if target_end <= target_start:
        raise ValueError("target_end must be after target_start")

    # Source dates (unique) and their classification
    src_dates = pd.DatetimeIndex(sorted(set(source_index.normalize())))
    src_by_type: dict[str, list[pd.Timestamp]] = {"weekday": [], "saturday": [], "sunday": []}
    for d in src_dates:
        src_by_type[day_type(d)].append(d)
    for k in src_by_type:
        src_by_type[k].sort()
    # Usage counter to break ties LRU-style (SPEC §7.2.2 property).
    src_use: dict[pd.Timestamp, int] = {d: 0 for d in src_dates}

    # Target dates
    tgt_dates = pd.date_range(
        start=target_start.normalize(),
        end=(target_end - pd.Timedelta(minutes=30)).normalize(),
        freq="D",
    )
    rows = []
    for tdate in tgt_dates:
        ttype = day_type(tdate)
        candidates = src_by_type[ttype]
        if not candidates:
            raise ValueError(f"No source dates of type {ttype}")
        tdoy = tdate.dayofyear
        # Pick candidate with smallest circular DOY distance; tie-break by lowest usage,
        # then earliest date for determinism.
        best = None
        best_key = None
        for c in candidates:
            d = _circular_doy_distance(tdoy, c.dayofyear)
            key = (d, src_use[c], c)
            if best_key is None or key < best_key:
                best_key = key
                best = c
        assert best is not None
        src_use[best] += 1
        day_offset = abs(tdate.dayofyear - best.dayofyear)
        rows.append(
            {
                "target_date": tdate,
                "source_date": best,
                "target_day_type": ttype,
                "source_day_type": day_type(best),
                "day_offset_days": int(day_offset),
                "is_exact_match": (ttype == day_type(best) and day_offset <= 7),
            }
        )
    by_date = pd.DataFrame(rows).set_index("target_date")

    # Expand to 30-min: for each target date, map each of its 48 intervals to the
    # same time-of-day on the source date.
    target_idx = pd.date_range(target_start, target_end - pd.Timedelta(minutes=30), freq="30min")
    out_rows = []
    for ts in target_idx:
        tdate = ts.normalize()
        sdate = by_date.loc[tdate, "source_date"]
        sts = sdate + pd.Timedelta(hours=ts.hour, minutes=ts.minute)
        out_rows.append(
            {
                "source_timestamp": sts,
                "target_day_type": by_date.loc[tdate, "target_day_type"],
                "source_day_type": by_date.loc[tdate, "source_day_type"],
                "day_offset_days": by_date.loc[tdate, "day_offset_days"],
                "is_exact_match": by_date.loc[tdate, "is_exact_match"],
            }
        )
    out = pd.DataFrame(out_rows, index=target_idx)
    out.index.name = "target_timestamp"
    return out


def remap_series(
    src: pd.Series,
    mapping: pd.DataFrame,
) -> pd.Series:
    """Project a source-indexed Series onto the calendar map's target index."""
    return mapping["source_timestamp"].map(src).rename(src.name).reindex(mapping.index)
