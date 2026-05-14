"""NEM12 parser — uses the ``nemreader`` library (SPEC §3.1).

Returns a tz-naive AWST 30-min DataFrame per (NMI, suffix).

E-channel suffixes (E1, E2, …) carry **kWh consumption** — these are added up
to give the gross import. B-channel suffixes (B1, …) carry **kWh export** and
are subtracted in :func:`net_from_nmi`. Q-channels carry reactive energy
(kVArh) and are surfaced separately.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)


def _to_kwh(value: float, uom: str) -> float:
    """Coerce reading units to kWh. Reactive (kVArh) is returned unchanged."""
    u = (uom or "").strip().lower()
    if u in ("kwh", ""):
        return value
    if u in ("wh", "w/h"):
        return value / 1000.0
    if u == "mwh":
        return value * 1000.0
    if u in ("kvarh", "kvah"):
        return value
    # Unknown — fall back to assuming kWh (with a warning).
    log.warning("Unknown NEM12 unit %r — treating as kWh", uom)
    return value


def _to_30min(df: pd.DataFrame) -> pd.DataFrame:
    """Normalise to 30-min intervals (sum for ≤30-min source, halve for 60-min)."""
    if df.empty:
        return df
    diffs = df.index.to_series().diff().dropna()
    if diffs.empty:
        return df
    src_minutes = int(diffs.mode().iloc[0].total_seconds() // 60)
    if src_minutes == 30:
        return df
    if src_minutes in (5, 15):
        # Aggregate energy upward.
        return df["kWh"].resample("30min").sum().to_frame(name="kWh")
    if src_minutes == 60:
        half = df["kWh"] / 2.0
        p1 = pd.Series(half.values, index=df.index, name="kWh")
        p2 = pd.Series(half.values, index=df.index + pd.Timedelta(minutes=30), name="kWh")
        return pd.concat([p1, p2]).sort_index().to_frame()
    raise ValueError(
        f"Unsupported NEM12 source interval {src_minutes} min — "
        f"expected one of (5, 15, 30, 60)"
    )


def parse_nem12(path: str | Path) -> dict[tuple[str, str], pd.DataFrame]:
    """Parse a NEM12 v2 file via ``nemreader``.

    Returns ``{(nmi, suffix): DataFrame}`` with a tz-naive period-starting
    ``Interval_Start`` index and a ``kWh`` column. AWST is assumed (no DST).
    """
    # Local import keeps the dependency optional at module-import time so the
    # rest of the package still works in tooling that strips nemreader out.
    from nemreader import read_nem_file

    path = Path(path)
    data = read_nem_file(str(path))
    result: dict[tuple[str, str], pd.DataFrame] = {}

    for nmi, channels in data.readings.items():
        for suffix, readings in channels.items():
            if not readings:
                continue
            rows: list[tuple[datetime, float, str]] = []
            non_a = 0
            for r in readings:
                val = _to_kwh(float(r.read_value or 0.0), r.uom)
                rows.append((r.t_start, val, r.quality_method or "A"))
                if (r.quality_method or "A") != "A":
                    non_a += 1
            df = (
                pd.DataFrame(rows, columns=["Interval_Start", "kWh", "quality"])
                .sort_values("Interval_Start")
                .drop_duplicates(subset="Interval_Start", keep="last")
                .set_index("Interval_Start")
            )
            non_a_pct = 100.0 * non_a / max(1, len(df))
            if non_a_pct > 5.0:
                log.warning(
                    "NMI %s suffix %s: %.1f%% of intervals have non-'A' quality flags",
                    nmi, suffix, non_a_pct,
                )
            df_out = _to_30min(df.drop(columns=["quality"]))
            if df_out.index.duplicated().any():
                raise ValueError(
                    "Duplicate timestamps after resample — possible DST artefact; "
                    "NEM12 from WA should be tz-naive AWST with no DST."
                )
            result[(nmi, suffix)] = df_out
    return result


def net_from_nmi(blocks: dict[tuple[str, str], pd.DataFrame], nmi: str) -> pd.DataFrame:
    """Return net consumption = ΣE − ΣB (gross import − export).

    SPEC §3.1. All E-channel suffixes (E1, E2, …) are summed as consumption.
    All B-channel suffixes are summed as export. If a Q-channel exists, its
    sum is surfaced as a ``kVArh`` column.
    """
    e_channels = {k: v for k, v in blocks.items() if k[0] == nmi and k[1].upper().startswith("E")}
    b_channels = {k: v for k, v in blocks.items() if k[0] == nmi and k[1].upper().startswith("B")}
    q_channels = {k: v for k, v in blocks.items() if k[0] == nmi and k[1].upper().startswith("Q")}
    # Loudly flag any other channels carrying material energy that we're about
    # to drop on the floor — most often K* (controlled load) or T* (sub-meter).
    other_channels = {
        k: v for k, v in blocks.items()
        if k[0] == nmi and not k[1].upper().startswith(("E", "B", "Q"))
    }
    for key, sub in other_channels.items():
        total_mwh = float(sub["kWh"].sum()) / 1000.0
        if total_mwh > 0.5:
            log.warning(
                "NMI %s channel %s carries %.1f MWh that is NOT being summed into "
                "consumption (E/K subtype not recognised). Review whether this "
                "represents site load that should be included.",
                nmi, key[1], total_mwh,
            )
    if not e_channels:
        raise KeyError(f"No E-channel (consumption) suffix for NMI {nmi}")

    df = None
    for _key, sub in e_channels.items():
        df = sub.copy() if df is None else df.add(sub.reindex(df.index, fill_value=0.0), fill_value=0.0)
    assert df is not None
    for _key, sub in b_channels.items():
        df["kWh"] = df["kWh"] - sub["kWh"].reindex(df.index, fill_value=0.0)
    if q_channels:
        q_sum = None
        for _key, sub in q_channels.items():
            q_sum = sub["kWh"].copy() if q_sum is None else q_sum.add(
                sub["kWh"].reindex(q_sum.index, fill_value=0.0), fill_value=0.0,
            )
        df["kVArh"] = q_sum.reindex(df.index, fill_value=0.0)
    return df
