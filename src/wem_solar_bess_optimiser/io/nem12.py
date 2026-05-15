"""NEM12 parser — uses the ``nemreader`` library (SPEC §3.1).

Returns a tz-naive AWST 30-min DataFrame per (NMI, suffix).

Channel-suffix conventions (NEM12 / WEM):

- **E\\*** — active import (kWh). Summed to gross import.
- **B\\*** — active export (kWh). Subtracted in :func:`net_from_nmi`.
- **Q\\*** — reactive import (kVArh). Pairs with E.
- **K\\*** — reactive export (kVArh). Pairs with B. *Not* controlled load.
- **T\\*** — apparent import (kVAh). Used directly for demand calcs; never
  summed into kWh (wrong unit).

If a T-channel is absent, :func:`net_from_nmi` derives import kVAh per
interval as ``sqrt(E² + Q²)``. Export kVAh is derived similarly from B and K
when both are present.
"""
from __future__ import annotations

import logging
from datetime import datetime
from pathlib import Path

import pandas as pd

log = logging.getLogger(__name__)


def _to_kwh(value: float, uom: str) -> float:
    """Coerce active-energy units to kWh; pass reactive/apparent values unchanged.

    kVArh and kVAh are *not* converted — they carry different physical units
    from kWh and are surfaced separately by :func:`net_from_nmi`.
    """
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


def _sanitise_nem12_400_rows(src: Path) -> Path:
    """Drop malformed ``400`` quality-event rows from a NEM12 file.

    Some metering exports emit ``400`` rows where the end interval is
    earlier than the start interval (e.g. ``400,29,28,S18,93,``). ``nemreader``
    rejects these with ``ValueError("End interval N is earlier than start
    interval M in 400 row.")`` and aborts the whole file, even though the
    300-row interval data itself is fine.

    This helper streams the file, drops 400 rows whose start > end (and 400
    rows that don't have at least 3 numeric fields), logs a warning with the
    line number of every dropped row, and returns either the original path
    (no sanitisation needed) or a sibling ``*.cleaned.<random>`` file path
    to hand to nemreader.
    """
    import re
    import tempfile

    lines = src.read_text(encoding="utf-8", errors="replace").splitlines(keepends=True)
    bad_indices: list[int] = []
    for i, line in enumerate(lines):
        if not line.startswith("400,"):
            continue
        # Field 2 = start interval, field 3 = end interval.
        parts = line.rstrip("\r\n").split(",")
        if len(parts) < 4:
            bad_indices.append(i)
            continue
        try:
            start_iv = int(parts[1])
            end_iv = int(parts[2])
        except ValueError:
            bad_indices.append(i)
            continue
        if end_iv < start_iv:
            bad_indices.append(i)
    if not bad_indices:
        return src
    for i in bad_indices:
        log.warning(
            "NEM12 %s line %d: dropping malformed 400 row (%s)",
            src.name, i + 1, lines[i].rstrip(),
        )
    cleaned_lines = [ln for i, ln in enumerate(lines) if i not in set(bad_indices)]
    fd, tmp_path = tempfile.mkstemp(
        prefix=f"{src.stem}.cleaned.", suffix=src.suffix,
    )
    try:
        with __import__("os").fdopen(fd, "w", encoding="utf-8", newline="") as fh:
            fh.writelines(cleaned_lines)
    except Exception:
        Path(tmp_path).unlink(missing_ok=True)
        raise
    log.warning(
        "NEM12 %s: dropped %d malformed 400 row(s); parsing cleaned copy",
        src.name, len(bad_indices),
    )
    return Path(tmp_path)


def parse_nem12(path: str | Path) -> dict[tuple[str, str], pd.DataFrame]:
    """Parse a NEM12 v2 file via ``nemreader``.

    Returns ``{(nmi, suffix): DataFrame}`` with a tz-naive period-starting
    ``Interval_Start`` index and a ``kWh`` column. AWST is assumed (no DST).

    Malformed 400 (quality-event) rows in the input are dropped at the
    line level before being handed to ``nemreader`` — see
    :func:`_sanitise_nem12_400_rows`.
    """
    # Local import keeps the dependency optional at module-import time so the
    # rest of the package still works in tooling that strips nemreader out.
    from nemreader import read_nem_file

    src_path = Path(path)
    parse_path = _sanitise_nem12_400_rows(src_path)
    try:
        data = read_nem_file(str(parse_path))
    finally:
        if parse_path != src_path:
            parse_path.unlink(missing_ok=True)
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
    """Return net consumption with reactive/apparent side columns.

    SPEC §3.1. Output columns:

    - ``kWh`` — net = ΣE − ΣB
    - ``kVArh_import`` — ΣQ (omitted if no Q-channel)
    - ``kVArh_export`` — ΣK (omitted if no K-channel)
    - ``kVAh_import`` — ΣT if present; else ``sqrt(E² + Q²)`` per interval
      (omitted if neither T nor Q exists)
    - ``kVAh_export`` — ``sqrt(B² + K²)`` per interval, when both B and K
      exist (omitted otherwise)
    """
    def pick(prefix: str) -> dict[tuple[str, str], pd.DataFrame]:
        return {
            k: v for k, v in blocks.items()
            if k[0] == nmi and k[1].upper().startswith(prefix)
        }

    e_ch = pick("E"); b_ch = pick("B"); q_ch = pick("Q")
    k_ch = pick("K"); t_ch = pick("T")

    known_prefixes = ("E", "B", "Q", "K", "T")
    other = {
        k: v for k, v in blocks.items()
        if k[0] == nmi and not k[1].upper().startswith(known_prefixes)
    }
    for key, sub in other.items():
        total_mwh = float(sub["kWh"].sum()) / 1000.0
        if total_mwh > 0.5:
            log.warning(
                "NMI %s channel %s carries %.1f MWh under an unrecognised suffix — "
                "review whether this should be summed into consumption.",
                nmi, key[1], total_mwh,
            )
    if not e_ch:
        raise KeyError(f"No E-channel (consumption) suffix for NMI {nmi}")

    def sum_blocks(group: dict[tuple[str, str], pd.DataFrame]) -> pd.Series | None:
        if not group:
            return None
        series = [sub["kWh"] for sub in group.values()]
        return pd.concat(series, axis=1).fillna(0.0).sum(axis=1)

    e_sum = sum_blocks(e_ch)
    b_sum = sum_blocks(b_ch)
    q_sum = sum_blocks(q_ch)
    k_sum = sum_blocks(k_ch)
    t_sum = sum_blocks(t_ch)

    assert e_sum is not None
    df = pd.DataFrame({"kWh": e_sum})
    if b_sum is not None:
        df["kWh"] = df["kWh"].sub(b_sum.reindex(df.index, fill_value=0.0), fill_value=0.0)
    if q_sum is not None:
        df["kVArh_import"] = q_sum.reindex(df.index, fill_value=0.0)
    if k_sum is not None:
        df["kVArh_export"] = k_sum.reindex(df.index, fill_value=0.0)
    if t_sum is not None:
        df["kVAh_import"] = t_sum.reindex(df.index, fill_value=0.0)
    elif q_sum is not None:
        e_a = e_sum.reindex(df.index, fill_value=0.0)
        q_a = q_sum.reindex(df.index, fill_value=0.0)
        df["kVAh_import"] = (e_a.pow(2) + q_a.pow(2)).pow(0.5)
    if b_sum is not None and k_sum is not None:
        b_a = b_sum.reindex(df.index, fill_value=0.0)
        k_a = k_sum.reindex(df.index, fill_value=0.0)
        df["kVAh_export"] = (b_a.pow(2) + k_a.pow(2)).pow(0.5)
    return df
