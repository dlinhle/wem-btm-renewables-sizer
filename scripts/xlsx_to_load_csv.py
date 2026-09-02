"""Convert an Excel interval-data workbook into the canonical load CSV.

The engine has no .xlsx reader — ``io/timeseries.py:load_csv`` goes straight to
``pd.read_csv``, and openpyxl is used only for Western Power price lists and for
*writing* output workbooks. Customer interval data routinely arrives as a
spreadsheet, so this converter is the missing front door.

Three transformations matter, and all three are load-bearing:

- The value column is renamed to exactly ``kWh``. ``load_csv`` tests
  ``"kwh" in {c.lower() for c in df.columns}`` — an equality test, not a
  substring one — so a header like ``Power Consumption (kWh)`` raises
  ``CSV missing kWh column``.
- The timestamp column is renamed to ``Interval_Start``.
- Timestamps are floored to the interval. Excel serial-date arithmetic leaves
  sub-second drift (``…23:30:00.004000``) on most rows; ``check_coverage``
  intersects the index against ``pd.date_range(..., freq="30min")`` and would
  score a drifted file as ~86 % gaps and refuse to load it.

Usage::

    python scripts/xlsx_to_load_csv.py --xlsx inputs/site.xlsx --out inputs/site.csv
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

import pandas as pd

CANONICAL_TS = "Interval_Start"
CANONICAL_VAL = "kWh"
# Same detection rule load_csv uses for its timestamp-column fallback.
_TS_HINTS = ("time", "interval", "date")


def _pick_column(df: pd.DataFrame, explicit: str | int | None, hints: tuple[str, ...],
                 what: str) -> str:
    """Resolve a column by name, 1-based position, or header keyword."""
    if explicit is not None:
        if isinstance(explicit, int) or str(explicit).isdigit():
            pos = int(explicit)
            if not 1 <= pos <= len(df.columns):
                raise SystemExit(
                    f"--{what}-col {pos} out of range; sheet has {len(df.columns)} columns"
                )
            return str(df.columns[pos - 1])
        if explicit not in df.columns:
            raise SystemExit(
                f"--{what}-col {explicit!r} not found. Columns: {list(df.columns)}"
            )
        return str(explicit)
    for col in df.columns:
        if any(h in str(col).lower() for h in hints):
            return str(col)
    raise SystemExit(
        f"Could not identify the {what} column automatically. "
        f"Pass --{what}-col. Columns: {list(df.columns)}"
    )


def convert(xlsx: Path, out: Path, sheet: str | int, timestamp_col, value_col,
            freq: str, decimals: int) -> pd.DataFrame:
    df = pd.read_excel(xlsx, sheet_name=sheet)
    if df.empty:
        raise SystemExit(f"{xlsx} sheet {sheet!r} has no data rows")

    ts_col = _pick_column(df, timestamp_col, _TS_HINTS, "timestamp")
    # The value column has no reliable keyword, so default to "the other one"
    # when the sheet is the common two-column shape.
    if value_col is None and len(df.columns) == 2:
        val_col = str([c for c in df.columns if c != ts_col][0])
    else:
        val_col = _pick_column(df, value_col, ("kwh", "kw", "consumption", "energy"), "value")

    ts = pd.to_datetime(df[ts_col], errors="coerce", dayfirst=True)
    if ts.isna().any():
        raise SystemExit(f"{int(ts.isna().sum())} timestamps failed to parse in {ts_col!r}")
    # Kill Excel's sub-second serial-date drift before check_coverage sees it.
    drifted = int((ts != ts.dt.floor(freq)).sum())
    ts = ts.dt.floor(freq)

    vals = pd.to_numeric(df[val_col], errors="coerce")
    if vals.isna().any():
        raise SystemExit(f"{int(vals.isna().sum())} non-numeric values in {val_col!r}")

    outdf = pd.DataFrame({CANONICAL_TS: ts, CANONICAL_VAL: vals.round(decimals)})
    outdf = outdf.sort_values(CANONICAL_TS).reset_index(drop=True)

    dupes = int(outdf[CANONICAL_TS].duplicated().sum())
    if dupes:
        raise SystemExit(
            f"{dupes} duplicate timestamps after flooring to {freq} — load_csv refuses "
            f"to silently dedupe, so resolve these in the source workbook first"
        )

    expected = pd.date_range(outdf[CANONICAL_TS].iloc[0], outdf[CANONICAL_TS].iloc[-1], freq=freq)
    missing = len(expected) - len(outdf)
    span_days = (outdf[CANONICAL_TS].iloc[-1] - outdf[CANONICAL_TS].iloc[0]).days + 1

    out.parent.mkdir(parents=True, exist_ok=True)
    outdf.to_csv(out, index=False)

    print(f"source      : {xlsx}  (sheet {sheet!r})")
    print(f"columns     : {ts_col!r} -> {CANONICAL_TS}, {val_col!r} -> {CANONICAL_VAL}")
    print(f"intervals   : {len(outdf)} at {freq}, {span_days} days")
    print(f"range       : {outdf[CANONICAL_TS].iloc[0]} .. {outdf[CANONICAL_TS].iloc[-1]}")
    print(f"floored     : {drifted} timestamps carried sub-interval drift")
    print(f"grid gaps   : {missing} missing interval(s) vs a continuous {freq} grid")
    print(f"annual total: {outdf[CANONICAL_VAL].sum() / 1000:.1f} MWh")
    print(f"min / max   : {outdf[CANONICAL_VAL].min():.3f} / {outdf[CANONICAL_VAL].max():.3f} kWh")
    print(f"wrote       : {out}")
    return outdf


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--xlsx", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--sheet", default=0,
                   help="sheet name or 0-based index (default: first sheet)")
    p.add_argument("--timestamp-col", default=None,
                   help="column name or 1-based position (default: auto-detect)")
    p.add_argument("--value-col", default=None,
                   help="column name or 1-based position (default: auto-detect)")
    p.add_argument("--freq", default="30min", help="interval cadence (default: 30min)")
    p.add_argument("--decimals", type=int, default=6)
    args = p.parse_args(argv)

    sheet = int(args.sheet) if str(args.sheet).isdigit() else args.sheet
    convert(args.xlsx, args.out, sheet, args.timestamp_col, args.value_col,
            args.freq, args.decimals)
    return 0


if __name__ == "__main__":
    sys.exit(main())
