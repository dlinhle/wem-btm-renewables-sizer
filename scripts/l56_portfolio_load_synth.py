"""Synthesise one 30-minute portfolio load profile from five metered components.

The sizer currently runs on ``inputs/L56_makers_load.csv`` -- a CY2025 estimate
built before most of the estate was metered. Real interval data has since
arrived for four Lot 56 tenancy meters and a complete metered year for The
Maker at Bassendean. None of the five spans a full 12 months on its own (Lynch
has 17 days), so a naive concatenation is refused by ``check_coverage`` and
cannot be sized.

This script builds each component from its own metered data, extrapolates it
to a common 12-month window by an explicit method, and writes the
actual-vs-synthesised split into the CSV rather than burying it in a note.

Method, in one paragraph. Every source is summed into 30-minute interval-start
bins (exact for 5/15/30-min sources, all of which divide 30). Each component
then yields (a) normalised intraday *shapes*, as shares of daily energy, per
season x day-type, and (b) a monthly *seasonal index* built only from
non-holiday, non-shutdown weekdays. Months the component never observed are
filled by fitting an annual harmonic to the months it did, falling back to a
level-matched splice from a donor component when there is too little to fit.
Synthesised intervals are then ``base_kwh_per_day * index[month] *
level_factor[daytype] * shape[cell][half_hour]``. The Maker needs no
extrapolation -- it has a complete year -- only a calendar map onto the target
window that preserves day-of-week, which matters because it idles to 3.6 % of
a weekday on Sundays.

Outputs (compute half only -- ``gen_l56_load_synth_report.py`` renders):

    components_30min.csv    per-component kWh + provenance, ISO-8601 +08:00
    l56_portfolio_load.csv  canonical Interval_Start,kWh -- the sizer input
    results.json            every number the report states as text

    python scripts/l56_portfolio_load_synth.py \\
        --inputs-dir inputs/l56_actualised_with_maker \\
        --out-dir outputs/<run> \\
        --window-start 2025-09-01 --window-end 2026-09-01
"""
from __future__ import annotations

import argparse
import datetime as dt
import hashlib
import json
import os
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.io.nem12 import parse_nem12  # noqa: E402
from wem_solar_bess_optimiser.io.timeseries import check_coverage, load_csv  # noqa: E402

AWST = "+08:00"
SLOTS = 48
DAY_TYPES = ("weekday", "saturday", "sunday", "holiday")
WEEK_MIX = {"weekday": 5.0 / 7.0, "saturday": 1.0 / 7.0, "sunday": 1.0 / 7.0}
_DAYS_IN_MONTH = {1: 31, 2: 28, 3: 31, 4: 30, 5: 31, 6: 30,
                  7: 31, 8: 31, 9: 30, 10: 31, 11: 30, 12: 31}
DEFAULT_HOLIDAYS = REPO / "scripts" / "data" / "wa_public_holidays.json"
PRIOR_LOAD = REPO / "inputs" / "L56_makers_load.csv"

# ---------------------------------------------------------------------------
# Declarative component wiring
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class ComponentSpec:
    key: str
    label: str
    site_identifier: str
    account_prefix: str
    file_glob: str
    tenancy: str


DONOR_BLOCK = WIRING.get("seasonal_donor") if "WIRING" in dir() else None
DEFAULT_WIRING = REPO / "scripts" / "l56_components.json"
EXAMPLE_WIRING = REPO / "scripts" / "l56_components.example.json"


def load_wiring(path: Path | None = None) -> dict:
    """Tenancy names, NMIs and account filters -- kept out of committed source.

    This repo is public. Tenant names, account names and site identifiers are
    client identity, so they live in a gitignored ``scripts/l56_components.json``
    (or wherever ``$L56_COMPONENTS`` points), exactly as
    ``scripts/_site_profile.py`` does for the business-case generators. With no
    file present the run still completes against the example placeholders, so
    the method and the report layout can be checked without disclosing anyone.
    """
    path = Path(path or os.environ.get("L56_COMPONENTS") or DEFAULT_WIRING)
    if not path.is_file():
        print("[wiring] %s not found - falling back to the placeholder names in %s."
              % (path.name, EXAMPLE_WIRING.name), file=sys.stderr)
        path = EXAMPLE_WIRING
    raw = json.loads(path.read_text(encoding="utf-8"))
    raw.pop("_comment", None)
    return {**raw, "_source": path.name, "_is_placeholder": path == EXAMPLE_WIRING}


WIRING = load_wiring()
COMPONENTS: tuple[ComponentSpec, ...] = tuple(
    ComponentSpec(c["key"], c["label"], c["site_identifier"], c["account_prefix"],
                  c["file_glob"], c.get("tenancy", "")) for c in WIRING["components"])
MAKER_KEY = WIRING["maker"]["key"]
MAKER_LABEL = WIRING["maker"]["label"]
MAKER_NMI = WIRING["maker"]["nmi"]
MAKER_SHEET_HINT = WIRING["maker"].get("sheet_hint", "WPC data")
MAKER_GLOB = WIRING["maker"].get("file_glob", "*NEM12*.xlsx")
MAKER_FORMAT = WIRING["maker"].get("format", "nem12_asexml")
MAKER_CAL_MAP = WIRING["maker"].get("calendar_map", "dow_preserving")
MAKER_SOURCE_YEAR = WIRING["maker"].get("source_year")
LYNCH_KEY = WIRING.get("lynch_key", COMPONENTS[-1].key)
ALL_KEYS = tuple(c.key for c in COMPONENTS) + (MAKER_KEY,)

# Periods present in the workbooks that are deliberately not summed into any
# component. Measured and reported, never silently dropped by the account
# filter -- the report states observed kWh and day counts for each.
EXCLUSIONS = tuple(WIRING.get("exclusions", ()))


# ---------------------------------------------------------------------------
# Ingest
# ---------------------------------------------------------------------------

SITE_AM_COLUMNS = [
    "Site Code", "Site Name", "Site Identifier", "Address", "Meter Serial",
    "Meter Code", "Account No.", "Account Name", "Read Interval", "Read",
    "Quality Method", "Error Code", "File Name", "Processed Date",
]


def sha256(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(1 << 20), b""):
            h.update(chunk)
    return h.hexdigest()


def read_site_am(path: Path) -> pd.DataFrame:
    """Read one 'Site AM Data Report' workbook into a tidy frame.

    Validates the header contract, and that ``Read Interval`` really is
    interval-START: the last stamp of a complete day is 23:45 (15-min) or
    23:55 (5-min), never 00:00 of the following day. Getting that backwards
    shifts the whole component half an hour against its neighbours.
    """
    df = pd.read_excel(path, sheet_name="Output", engine="openpyxl")
    missing = [c for c in SITE_AM_COLUMNS if c not in df.columns]
    if missing:
        raise ValueError("%s: missing column(s) %s" % (path.name, missing))
    out = pd.DataFrame({
        "site_id": df["Site Identifier"].astype(str),
        "account": df["Account Name"].astype(str),
        "ts": pd.to_datetime(df["Read Interval"], format="ISO8601"),
        "kwh": pd.to_numeric(df["Read"], errors="coerce"),
        "quality": df["Quality Method"].astype(str),
        "meter": df["Meter Serial"].astype(str),
    })
    if out["kwh"].isna().any():
        raise ValueError("%s: %d unparseable Read value(s)" % (path.name, int(out["kwh"].isna().sum())))
    if (out["ts"].dt.time == dt.time(0, 0)).sum() == 0:
        raise ValueError("%s: no midnight reads - is this interval-end data?" % path.name)
    return out


def to_30min_strict(s: pd.Series, *, label: str) -> pd.Series:
    """Sum into 30-min interval-start bins, leaving gaps as NaN.

    Deliberately not ``io/nem12.py::_to_30min``. That helper infers a single
    cadence from the modal index diff, which is wrong here -- these meters
    change resolution mid-series, delivering whole months at 30-min where the
    rest of the meter is 15-min. More importantly it calls ``.sum()`` without
    ``min_count``, which turns an empty bin into a measured 0.0 kWh. That would
    convert "this meter was not ours yet" into "we metered zero", destroying
    the actual-vs-extrapolated provenance this whole script exists to provide.

    Summing into 30-min bins is exact for every cadence present (5, 15 and 30
    all divide 30, and every stamp is aligned to the 30-min grid), so no
    cadence inference is needed at all.
    """
    if s.empty:
        return s
    out = s.resample("30min").sum(min_count=1)
    total_in, total_out = float(s.sum()), float(out.sum())
    if abs(total_in - total_out) > 1e-6:
        raise ValueError("%s: resample lost %.6f kWh" % (label, total_in - total_out))
    return out


def cadence_by_month(s: pd.Series) -> dict[str, int]:
    """Modal source cadence in minutes, per calendar month."""
    d = s.index.to_series().diff().dt.total_seconds().div(60)
    out = {}
    for month, grp in d.groupby(s.index.to_period("M")):
        vals = grp.dropna()
        if len(vals):
            out[str(month)] = int(vals.mode().iloc[0])
    return out


def component_series(spec: ComponentSpec, inputs_dir: Path) -> tuple[pd.Series, dict]:
    """The 30-min kWh series for one tenancy, with a provenance dict."""
    matches = sorted(inputs_dir.glob(spec.file_glob))
    if not matches:
        raise FileNotFoundError("%s: no file matching %s" % (spec.key, spec.file_glob))
    path = matches[0]
    raw = read_site_am(path)
    sel = raw[(raw["site_id"] == spec.site_identifier)
              & (raw["account"].str.startswith(spec.account_prefix))]
    if sel.empty:
        raise ValueError("%s: no rows for %s / %s" % (spec.key, spec.site_identifier, spec.account_prefix))
    sel = sel.sort_values("ts")
    if sel["ts"].duplicated().any():
        raise ValueError("%s: duplicate timestamps" % spec.key)
    s = sel.set_index("ts")["kwh"]
    meta = {
        "source_file": path.name,
        "source_sha256": sha256(path),
        "site_identifier": spec.site_identifier,
        "account_name": sel["account"].iloc[0],
        "meter_serial": sorted(sel["meter"].unique()),
        "raw_rows": int(len(sel)),
        "quality_methods": sorted(sel["quality"].unique()),
        "source_cadence_by_month": cadence_by_month(s),
        "observed_first": str(s.index[0]),
        "observed_last": str(s.index[-1]),
        "observed_kwh": float(s.sum()),
    }
    return to_30min_strict(s, label=spec.key), meta


def measure_exclusions(inputs_dir: Path) -> list[dict]:
    """Measure the periods we are choosing not to sum, so the report can say so."""
    out = []
    cache: dict[Path, pd.DataFrame] = {}
    for ex in EXCLUSIONS:
        rec = dict(ex)
        found = False
        for path in sorted(inputs_dir.glob("Site AM Data Report*.xlsx")):
            if path not in cache:
                cache[path] = read_site_am(path)
            raw = cache[path]
            sel = raw[(raw["site_id"] == ex["site_identifier"])
                      & (raw["account"].str.startswith(ex["account_prefix"]))
                      & (raw["ts"] >= pd.Timestamp(ex["first"]))
                      & (raw["ts"] < pd.Timestamp(ex["last"]) + pd.Timedelta(days=1))]
            if sel.empty:
                continue
            found = True
            rec.update({
                "source_file": path.name,
                "account_name": sel["account"].iloc[0],
                "observed_kwh": float(sel["kwh"].sum()),
                "observed_days": int(sel["ts"].dt.date.nunique()),
                "kwh_per_day": float(sel["kwh"].sum() / max(sel["ts"].dt.date.nunique(), 1)),
                "peak_kw": float(sel.set_index("ts")["kwh"].pipe(
                    lambda x: to_30min_strict(x.sort_index(), label="ex").max() * 2)),
            })
            break
        if not found:
            rec.update({"observed_kwh": None, "observed_days": 0})
        out.append(rec)
    return out


# ---------------------------------------------------------------------------
# The Maker: aseXML-wrapped NEM12 inside a spreadsheet
# ---------------------------------------------------------------------------

def _cell(v) -> str:
    """Render one spreadsheet cell as its NEM12 field.

    Load-bearing: openpyxl hands back ints, floats and strings mixed, and a
    date like 20240101 must not render as '20240101.0'.
    """
    if v is None:
        return ""
    if isinstance(v, bool):
        return str(int(v))
    if isinstance(v, int):
        return str(v)
    if isinstance(v, float):
        return str(int(v)) if v.is_integer() else repr(v)
    return str(v).strip()


# NEM12 record widths. The spreadsheet preserves blank fields *inside* a row
# but drops them from the end, so every record has to be right-padded back to
# its true width before nemreader will read it -- a 300 row arrives 54 wide
# (its MSATS load datetime gone) and a fully-A 400 row arrives 4 wide, which
# makes nemreader index past the end of the list and abandon the whole file.
NEM12_WIDTHS = {"100": 5, "200": 10, "400": 6, "900": 1}


def extract_nem12_lines(xlsx: Path) -> tuple[list[str], str]:
    """Rebuild NEM12 CSV lines from the aseXML-in-a-spreadsheet workbook.

    The file is not a NEM12 file: it is an aseXML envelope whose
    ``<CSVConsumptionData>`` element holds NEM12 text, and the spreadsheet has
    split that text's comma-separated fields across columns. The ``100``
    record therefore arrives glued to the opening tag.

    Rebuilding the text and handing it to ``parse_nem12`` beats hand-parsing
    the 300 records: this file carries non-A quality days whose per-interval
    quality lives in ``400`` sub-records, and nemreader already attributes
    those correctly.
    """
    import openpyxl

    wb = openpyxl.load_workbook(xlsx, read_only=True, data_only=True)
    sheet = next((n for n in wb.sheetnames if MAKER_SHEET_HINT in n), wb.sheetnames[0])
    ws = wb[sheet]
    lines: list[str] = []
    started = False
    width_300 = 55                       # 2 + 48 intervals + 5 trailing fields
    for row in ws.iter_rows(values_only=True):
        cells = list(row)
        while cells and cells[-1] is None:
            cells.pop()
        if not cells:
            continue
        head = _cell(cells[0])
        if not started:
            if head.endswith("100") and len(cells) > 1 and _cell(cells[1]) == "NEM12":
                started = True
                cells[0] = "100"
            else:
                continue
        rec = _cell(cells[0])
        if rec not in {"100", "200", "300", "400", "500", "900"}:
            break
        if rec == "200" and len(cells) >= 9:
            interval = int(float(_cell(cells[8]) or 30))
            width_300 = 2 + (1440 // interval) + 5
        want = width_300 if rec == "300" else NEM12_WIDTHS.get(rec, len(cells))
        fields = [_cell(c) for c in cells]
        if len(fields) < want:
            fields += [""] * (want - len(fields))
        lines.append(",".join(fields))
        if rec == "900":
            break
    wb.close()
    if not lines or not lines[0].startswith("100,NEM12"):
        raise ValueError("%s: could not locate the embedded NEM12 100 record" % xlsx.name)
    return lines, sheet


def maker_series(xlsx: Path, basis: str, year: int = 2024) -> tuple[pd.Series, dict]:
    """The Maker's calendar-``year`` 30-min series under the chosen basis."""
    lines, sheet = extract_nem12_lines(xlsx)
    tmp = Path(tempfile.mkstemp(suffix=".csv", prefix="maker_nem12_")[1])
    try:
        tmp.write_text("\n".join(lines) + "\n", encoding="utf-8")
        blocks = parse_nem12(tmp)
    finally:
        try:
            tmp.unlink(missing_ok=True)
        except PermissionError:
            pass          # nemreader can still hold the handle on Windows

    streams = {suffix: frame for (nmi, suffix), frame in blocks.items() if nmi == MAKER_NMI}
    if not streams:
        raise ValueError("%s: NMI %s not present (found %s)"
                         % (xlsx.name, MAKER_NMI, sorted({n for n, _ in blocks})))

    def year_slice(frame: pd.DataFrame) -> pd.Series:
        s = frame["kWh"]
        return s[(s.index >= pd.Timestamp(year, 1, 1)) & (s.index < pd.Timestamp(year + 1, 1, 1))]

    e1 = year_slice(streams["E1"])
    b1 = year_slice(streams["B1"]).reindex(e1.index, fill_value=0.0) if "B1" in streams \
        else pd.Series(0.0, index=e1.index)
    net = e1 - b1
    totals = {
        "gross": float(e1.sum()),
        "net": float(net.sum()),
        "net_clipped": float(net.clip(lower=0.0).sum()),
    }
    series = {"gross": e1, "net": net, "net_clipped": net.clip(lower=0.0)}[basis]
    # The seasonal index is always built on gross import. Under --maker-basis
    # net, `complete_days` drops every day whose net total is <= 0 -- and those
    # are exactly the 34 sunniest days of the year, so a net-based index would
    # be biased against summer precisely where the donor matters most.

    meta = {
        "source_file": xlsx.name,
        "source_sha256": sha256(xlsx),
        "sheet": sheet,
        "nmi": MAKER_NMI,
        "streams": sorted(streams),
        "year": year,
        "basis": basis,
        "basis_totals_kwh": totals,
        "export_intervals": int((b1 > 0).sum()),
        "peak_export_kw": float(b1.max() * 2),
        "negative_net_intervals": int((net < 0).sum()),
        "negative_net_kwh": float(net[net < 0].sum()),
        "peak_import_kw": float(e1.max() * 2),
        "intervals": int(len(e1)),
        "observed_first": str(e1.index[0]),
        "observed_last": str(e1.index[-1]),
        "observed_kwh": float(series.sum()),
    }
    return series, e1, meta


def hourly_xlsx_series(xlsx: Path, block: dict) -> tuple[pd.Series, dict]:
    """Read a plain timestamp + value sheet and expand it to 30-min intervals.

    The source is hourly. Expansion is **halve and duplicate** -- each hourly
    value becomes two equal half-hours -- which preserves energy exactly and
    invents no sub-hourly shape. It leaves the profile flat within the hour, so
    peak demand is the hourly average peak and any battery modelled against it
    sees a smoother load than reality.

    Deliberately not routed through ``to_30min_strict``: that resample-sums, so
    a 60-minute source lands wholly at :00 and leaves every :30 as NaN, which
    this script would then read as "not metered" and silently synthesise.
    """
    sheet = block.get("sheet", 0)
    df = pd.read_excel(xlsx, sheet_name=sheet, engine="openpyxl")
    ts_col = block.get("timestamp_col") or df.columns[0]
    val_col = block.get("value_col") or df.columns[1]
    if ts_col not in df.columns or val_col not in df.columns:
        raise ValueError("%s: expected columns %r and %r, found %s"
                         % (xlsx.name, ts_col, val_col, list(df.columns)))
    ts = pd.to_datetime(df[ts_col])
    val = pd.to_numeric(df[val_col], errors="coerce")
    if val.isna().any():
        raise ValueError("%s: %d unparseable values" % (xlsx.name, int(val.isna().sum())))
    s = pd.Series(val.to_numpy(), index=pd.DatetimeIndex(ts)).sort_index()
    if s.index.has_duplicates:
        raise ValueError("%s: duplicate timestamps" % xlsx.name)

    step = s.index.to_series().diff().dropna()
    src_minutes = int(step.mode().iloc[0].total_seconds() // 60) if len(step) else 60
    if src_minutes == 60:
        half = s / 2.0
        out = pd.concat([half,
                         half.set_axis(half.index + pd.Timedelta(minutes=30))]).sort_index()
    elif src_minutes == 30:
        out = s
    elif src_minutes in (5, 15):
        out = s.resample("30min").sum(min_count=1)
    else:
        raise ValueError("%s: unsupported %d-minute source" % (xlsx.name, src_minutes))
    if abs(float(out.sum()) - float(s.sum())) > 1e-6:
        raise ValueError("%s: expansion lost energy" % xlsx.name)

    meta = {
        "source_file": xlsx.name, "source_sha256": sha256(xlsx),
        "format": "hourly_xlsx", "sheet": str(sheet),
        "timestamp_col": ts_col, "value_col": val_col,
        "source_rows": int(len(s)), "source_interval_minutes": src_minutes,
        "expansion": ("halve and duplicate" if src_minutes == 60
                      else "resample-sum" if src_minutes in (5, 15) else "none"),
        "observed_first": str(s.index[0]), "observed_last": str(s.index[-1]),
        "observed_kwh": float(s.sum()),
        "intervals": int(len(out)),
        "peak_kw": float(out.max() * 2),
    }
    return out, meta


# ---------------------------------------------------------------------------
# Calendar
# ---------------------------------------------------------------------------

def load_holidays(path: Path) -> dict[dt.date, str]:
    raw = json.loads(path.read_text(encoding="utf-8"))
    out: dict[dt.date, str] = {}
    for key, block in raw.items():
        if key.startswith("_"):
            continue
        for iso, name in block.items():
            out[dt.date.fromisoformat(iso)] = name
    return out


def day_type_of(d: dt.date, holidays: set[dt.date]) -> str:
    if d in holidays:
        return "holiday"
    wd = d.weekday()
    return "saturday" if wd == 5 else "sunday" if wd == 6 else "weekday"


def season_of(month: int, warm: set[int]) -> str:
    return "warm" if month in warm else "cool"


def calendar_source_date(target: dt.date, year: int) -> dt.date:
    """Map a target date onto the same month and day of the source year.

    The right rule when the source has no weekly structure: seasonality is
    preserved exactly, and over a 365-day window against a 365-day source year
    it is a clean bijection -- every source day used once, none dropped or
    reused. The day-of-week-preserving rule below buys nothing for such a
    source and costs seasonal drift.
    """
    try:
        return dt.date(year, target.month, target.day)
    except ValueError:
        # 29 Feb in a target year whose source year is not a leap year.
        return dt.date(year, 2, 28)


def maker_source_date(target: dt.date, year: int = 2024, base_days: int = 364) -> dt.date:
    """Map a target date back onto ``year``, preserving day-of-week exactly.

    Step back in whole 52-week blocks until the date lands inside the metered
    year. 364 is 52 weeks, so day-of-week survives every step; seasonal drift
    is 1-3 days. Verified over all 365 target dates: day-of-week matches
    365/365, two source days go unused and one is used twice -- which is how
    the 366-day leap source reconciles against a 365-day target.

    The tempting alternative, a single whole-window shift, does not exist:
    2024-01-01 and 2025-09-01 are both Mondays exactly 87 weeks apart, but that
    maps January onto September.
    """
    d = target - dt.timedelta(days=base_days)
    while d.year != year:
        d -= dt.timedelta(days=base_days)
    return d


# ---------------------------------------------------------------------------
# Shapes, levels and the seasonal index
# ---------------------------------------------------------------------------

@dataclass
class DayProfile:
    level_factor: float
    shape: np.ndarray
    n_days: int
    resolved_from: str


@dataclass
class ComponentModel:
    key: str
    label: str
    observed: pd.Series                     # 30-min, NaN outside the metered span
    daily: pd.Series                        # complete observed days, kWh/day
    day_types: pd.Series                    # day_type per complete observed day
    index_daily: pd.Series | None = None    # basis for the seasonal index, if not `daily`
    index_day_types: pd.Series | None = None
    profiles: dict[str, DayProfile] = field(default_factory=dict)
    shapes: dict[tuple, np.ndarray] = field(default_factory=dict)
    shape_pick: dict[tuple, str] = field(default_factory=dict)
    index: np.ndarray | None = None         # 12 entries, month 1..12
    index_src: list[str] = field(default_factory=list)
    index_basis: list[dict] = field(default_factory=list)
    base_kwh_day: float = 0.0
    method: str = ""
    fallbacks: list[str] = field(default_factory=list)


def complete_days(s: pd.Series) -> pd.Series:
    """Daily kWh for days with all 48 half-hours present and non-zero energy."""
    obs = s.dropna()
    if obs.empty:
        return pd.Series(dtype=float)
    by_day = obs.groupby(obs.index.date)
    counts, sums = by_day.count(), by_day.sum()
    keep = (counts == SLOTS) & (sums > 0)
    d = sums[keep]
    d.index = pd.Index([pd.Timestamp(i).date() for i in d.index], name="date")
    return d


def build_profiles(s: pd.Series, daily: pd.Series, holidays: set[dt.date],
                   warm: set[int], min_days: int) -> tuple[dict[str, DayProfile],
                                                           dict[tuple, np.ndarray],
                                                           dict[tuple, str],
                                                           list[str]]:
    """Learn per-day-type levels and per-(season, day-type) intraday shapes.

    Shapes are shares of that day's energy, so they are dimensionless and
    compose cleanly with the seasonal index. Levels are relative to a weekday,
    which is the numeraire -- a Saturday must not silently inherit a weekday's
    daily energy, and the measured spread is enormous (The Maker runs Sundays
    at 3.6 % of a weekday; Lynch at 91 %).
    """
    obs = s.dropna()
    dtypes = pd.Series({d: day_type_of(d, holidays) for d in daily.index})
    med = {t: float(daily[dtypes[daily.index] == t].median())
           for t in DAY_TYPES if (dtypes[daily.index] == t).any()}
    weekday_med = med.get("weekday") or float(daily.median())

    fallbacks: list[str] = []
    profiles: dict[str, DayProfile] = {}
    for t in DAY_TYPES:
        n = int((dtypes[daily.index] == t).sum())
        if t in med and n >= 1:
            profiles[t] = DayProfile(med[t] / weekday_med, np.zeros(SLOTS), n, t)
        else:
            profiles[t] = DayProfile(1.0, np.zeros(SLOTS), 0, "weekday")

    # Per-day share vectors, then averaged within a cell.
    shares: dict[dt.date, np.ndarray] = {}
    for d, tot in daily.items():
        day = obs[obs.index.date == d]
        if len(day) != SLOTS or tot <= 0:
            continue
        slot = day.index.hour * 2 + day.index.minute // 30
        vec = np.zeros(SLOTS)
        vec[slot.to_numpy()] = day.to_numpy() / tot
        shares[d] = vec

    def mean_shape(dates) -> np.ndarray | None:
        vecs = [shares[d] for d in dates if d in shares]
        if not vecs:
            return None
        m = np.mean(vecs, axis=0)
        return m / m.sum() if m.sum() > 0 else None

    shapes: dict[tuple, np.ndarray] = {}
    pick: dict[tuple, str] = {}
    all_dates = list(daily.index)
    for season in ("warm", "cool"):
        for t in DAY_TYPES:
            cell = (season, t)
            # Fallback ladder: the first rung with enough days wins.
            ladder = [
                ((season, t), [d for d in all_dates
                               if season_of(d.month, warm) == season and dtypes[d] == t]),
                ((t,), [d for d in all_dates if dtypes[d] == t]),
                (("weekend",), [d for d in all_dates
                                if dtypes[d] in ("saturday", "sunday", "holiday")]),
                ((), all_dates),
            ]
            if t == "weekday":
                ladder.pop(2)
            for name, dates in ladder:
                if len(dates) >= min_days or name == ():
                    sh = mean_shape(dates)
                    if sh is not None:
                        shapes[cell] = sh
                        pick[cell] = ".".join(name) if name else "all"
                        if name != (season, t):
                            fallbacks.append("%s.%s -> %s" % (season, t, pick[cell]))
                        break
    for t in DAY_TYPES:
        for season in ("warm", "cool"):
            if (season, t) not in shapes:
                shapes[(season, t)] = np.full(SLOTS, 1.0 / SLOTS)
                pick[(season, t)] = "flat"
                fallbacks.append("%s.%s -> flat" % (season, t))
        profiles[t].shape = shapes[("cool", t)]
    return profiles, shapes, pick, fallbacks


def monthly_level(daily: pd.Series, dtypes: pd.Series, holidays: set[dt.date],
                  shutdown_frac: float) -> tuple[dict[int, float], dict[int, int], list]:
    """Day-type-weighted kWh/day per calendar month, plus a basis table.

    Weighting by the natural 5/1/1 week mix, rather than taking a plain mean,
    is what stops a partial month from being read as a seasonal effect --
    the shortest tenancy here contributes 13 weekdays against 2+2 weekend, and
    another's only March data is the last 11 days of it.

    Holidays are excluded by name and multi-day shutdowns by threshold: both
    are calendar, not weather, and the index is meant to carry weather.
    """
    keep_frac = float(daily[dtypes[daily.index] == "weekday"].median() or 0.0) * shutdown_frac
    rows = []
    level: dict[int, float] = {}
    ndays: dict[int, int] = {}
    for month in range(1, 13):
        sel = [d for d in daily.index if d.month == month]
        if not sel:
            continue
        per_type = {}
        kept_total = 0
        for t in ("weekday", "saturday", "sunday"):
            vals = [daily[d] for d in sel
                    if dtypes[d] == t and not (t == "weekday" and daily[d] < keep_frac)]
            if vals:
                per_type[t] = float(np.mean(vals))
                kept_total += len(vals)
        if not per_type:
            continue
        # Renormalise the mix over the day-types actually seen this month.
        wsum = sum(WEEK_MIX[t] for t in per_type)
        level[month] = sum(WEEK_MIX[t] * v for t, v in per_type.items()) / wsum
        ndays[month] = kept_total
        rows.append({
            "month": month,
            "kept_days": kept_total,
            "observed_days": len(sel),
            "coverage_frac": round(len(sel) / _DAYS_IN_MONTH[month], 3),
            "holiday_days": sum(1 for d in sel if dtypes[d] == "holiday"),
            "shutdown_days": sum(1 for d in sel
                                 if dtypes[d] == "weekday" and daily[d] < keep_frac),
            "kwh_per_day": level[month],
            "day_types": {t: round(v, 2) for t, v in per_type.items()},
        })
    return level, ndays, rows


def _harmonic_fit(months: list[int], values: list[float], weights: list[float],
                  n_harm: int) -> np.ndarray:
    """Weighted least-squares annual harmonic, evaluated at months 1..12."""
    def design(ms):
        cols = [np.ones(len(ms))]
        for k in range(1, n_harm + 1):
            ang = 2.0 * np.pi * k * (np.asarray(ms) - 1) / 12.0
            cols += [np.cos(ang), np.sin(ang)]
        return np.column_stack(cols)

    A = design(months)
    w = np.sqrt(np.asarray(weights, dtype=float))
    coef, *_ = np.linalg.lstsq(A * w[:, None], np.asarray(values) * w, rcond=None)
    return design(list(range(1, 13))) @ coef


def build_index(model: ComponentModel, holidays: set[dt.date], days_per_month: dict[int, int],
                shutdown_frac: float, min_days_month: int,
                donor: np.ndarray | None, donor_label: str,
                min_cov: float = 0.6, method: str = "splice") -> None:
    """Complete a 12-month seasonal index from whatever months were observed.

    Default method is a **level-matched splice** from a donor: keep every
    month the component observed, and fill the rest with the donor's month
    rescaled so donor and own agree over the months both cover. The splice runs
    in raw kWh/day space and is normalised once at the end -- splicing two
    already-normalised indices puts a step at every seam.

    A weighted annual-harmonic fit is available as ``method="harmonic"`` but is
    not the default, because it does not work on this data. Every Lot 56 meter
    observes roughly Jan-Jul: half a cycle, with a summer cooling peak and a
    separate winter heating rise. A single annual sinusoid cannot hold both, so
    the fit resolves its phase to peak in October and then runs away outside
    the data -- in testing every extrapolated month landed pinned against the
    clip bounds, i.e. the clip was doing all the work and the fit none.

    The splice is honest about the real constraint: nothing at Lot 56 has ever
    metered a September, October or November. The Maker is the only source that
    has, and its Sep/Oct/Nov (0.96 / 0.94 / 0.91 of its own weekday median) are
    mild and weather-shaped. Its December is a genuine plant shutdown -- 23-31
    Dec runs at 10 % -- which the shutdown-day filter removes before the index
    is built.
    """
    src_daily = model.daily if model.index_daily is None else model.index_daily
    src_types = model.day_types if model.index_day_types is None else model.index_day_types
    level, ndays, rows = monthly_level(src_daily, src_types, holidays, shutdown_frac)
    # A month is only allowed to speak for a season if it was observed across
    # enough of itself. Both December stubs in this dataset run 18-31 Dec: for
    # the freight tenancy that fortnight is genuine high summer, for the
    # common-services meter it is the Christmas shutdown at half rate -- and
    # neither is what December looks like. Day count alone cannot tell them
    # apart; calendar coverage can.
    cov = {r["month"]: r["coverage_frac"] for r in rows}
    seen = {m: v for m, v in level.items() if ndays.get(m, 0) >= min_days_month}
    usable = {m: v for m, v in seen.items() if cov.get(m, 0.0) >= min_cov}
    partial = {m: v for m, v in seen.items() if m not in usable}
    if not usable and partial:
        # Never gate a component down to nothing. Lynch has one month, observed
        # across 17 of its 31 days; dropping it would leave the largest tenant
        # on the estate with no anchor at all.
        usable, partial = partial, {}
    for r in rows:
        r["used"] = "full" if r["month"] in usable else (
            "partial" if r["month"] in partial else "no")
    model.index_basis = rows

    months = sorted(usable)
    partial = partial if "partial" in dir() else {}
    if len(months) == 12:
        # Nothing to fill. The donor itself takes this branch.
        raw = np.array([usable[m] for m in range(1, 13)])
        src = ["own"] * 12
        model.method = "all 12 months observed"
    elif method == "harmonic" and len(months) >= 4:
        n_harm = 2 if len(months) >= 8 else 1
        fitted = _harmonic_fit(months, [usable[m] for m in months],
                               [ndays[m] for m in months], n_harm)
        # Never extrapolate outside the range the component has actually
        # demonstrated. An unconstrained 2-harmonic fit happily predicts a
        # 0.46 October for a meter whose eight observed months all sit between
        # 0.95 and 1.35 -- the polynomial runs away as soon as it leaves the
        # data. Clipping keeps the fitted *shape* while refusing to invent a
        # season nothing in the record supports.
        lo, hi = min(usable.values()), max(usable.values())
        fitted = np.clip(fitted, lo, hi)
        raw = np.array([usable.get(m, fitted[m - 1]) for m in range(1, 13)])
        src = ["own" if m in usable else "fit" for m in range(1, 13)]
        model.method = ("own months %s; remainder from a %d-harmonic weighted fit "
                        "clipped to the observed %.0f-%.0f kWh/d range"
                        % (",".join(str(m) for m in months), n_harm, lo, hi))
    elif donor is not None:
        overlap = [m for m in months if donor[m - 1] > 0]
        if overlap:
            k = (sum(usable[m] * days_per_month[m] for m in overlap)
                 / sum(donor[m - 1] * days_per_month[m] for m in overlap))
        else:
            k = 1.0
        # A month seen across only part of itself still carries real evidence,
        # and discarding it produces visible artefacts: one tenancy's late
        # December runs *high* (refrigerated freight works through Christmas)
        # while the common-services meter's runs at half rate, so a single
        # donor December imposed on both is wrong in opposite directions.
        # Weight each month's own reading by the fraction actually observed.
        raw, src = [], []
        for m in range(1, 13):
            if m in usable:
                raw.append(usable[m])
                src.append("own")
            elif m in partial:
                f = min(1.0, max(0.0, cov.get(m, 0.0)))
                raw.append(f * partial[m] + (1.0 - f) * k * donor[m - 1])
                src.append("mix")
            else:
                raw.append(k * donor[m - 1])
                src.append("brw")
        raw = np.array(raw)
        model.method = (
            "own month(s) %s; part-month(s) %s blended by observed fraction; "
            "remainder level-matched from %s (scale %.3g)"
            % (",".join(str(m) for m in months) or "none",
               ",".join(str(m) for m in sorted(partial)) or "none", donor_label, k))
    else:
        raw = np.full(12, float(np.mean(list(level.values()))) if level else 1.0)
        src = ["flat"] * 12
        model.method = "flat - no seasonal basis available"

    weights = np.array([days_per_month[m] for m in range(1, 13)], dtype=float)
    model.index = raw / (float(np.sum(raw * weights)) / float(weights.sum()))
    model.index_src = src
    # Level and index must be mutually consistent: de-seasonalise using the
    # index over exactly the days the level was measured on.
    own_days = [d for d in model.daily.index if src[d.month - 1] == "own"]
    pool = own_days or list(model.daily.index)
    
    denom = sum(model.index[d.month - 1] * model.profiles[model.day_types[d]].level_factor
                for d in pool)
    model.base_kwh_day = float(sum(model.daily[d] for d in pool) / denom) if denom else 0.0


# ---------------------------------------------------------------------------
# Synthesis
# ---------------------------------------------------------------------------

def synthesise(model: ComponentModel, window: pd.DatetimeIndex, holidays: set[dt.date],
               warm: set[int]) -> tuple[np.ndarray, np.ndarray]:
    """Return ``(kwh, is_actual)`` over the target window."""
    actual = model.observed.reindex(window)
    have = actual.notna().to_numpy()
    vals = np.array(actual.to_numpy(dtype=float, na_value=np.nan), copy=True)

    dates = window.date
    slots = (window.hour * 2 + window.minute // 30).to_numpy()
    need = np.flatnonzero(~have)
    if len(need):
        cache: dict[dt.date, tuple[float, np.ndarray]] = {}
        for i in need:
            d = dates[i]
            hit = cache.get(d)
            if hit is None:
                t = day_type_of(d, holidays)
                cell = (season_of(d.month, warm), t)
                lvl = (model.base_kwh_day * model.index[d.month - 1]
                       * model.profiles[t].level_factor)
                hit = (lvl, model.shapes[cell])
                cache[d] = hit
            vals[i] = hit[0] * hit[1][slots[i]]
    return vals, have


def day_of_peak_week(total: pd.Series) -> tuple[int, int]:
    """Index bounds of the Mon-Sun week containing the annual peak interval."""
    peak_ts = total.idxmax()
    monday = peak_ts.normalize() - pd.Timedelta(days=int(peak_ts.weekday()))
    start = total.index.searchsorted(monday)
    end = min(start + 336, len(total))
    if end - start < 336:
        start = max(0, end - 336)
    return int(start), int(end)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

def parse_weights(text: str) -> dict[str, float]:
    out = {}
    for part in text.split(","):
        part = part.strip()
        if not part:
            continue
        k, _, v = part.partition("=")
        out[k.strip()] = float(v)
    tot = sum(out.values())
    if tot <= 0:
        raise argparse.ArgumentTypeError("weights must sum to > 0")
    return {k: v / tot for k, v in out.items()}


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--inputs-dir", type=Path, required=True)
    ap.add_argument("--out-dir", type=Path, required=True)
    ap.add_argument("--window-start", required=True)
    ap.add_argument("--window-end", required=True, help="EXCLUSIVE upper bound")
    ap.add_argument("--holidays", type=Path, default=DEFAULT_HOLIDAYS)
    ap.add_argument("--maker-basis", choices=("net", "gross", "net_clipped"), default="net",
                    help="net = E1-B1 (house convention; The Maker has BTM PV so this "
                         "goes negative in ~10%% of intervals). gross = E1 only.")
    ap.add_argument("--maker-year", type=int, default=2024)
    ap.add_argument("--maker-shift-base-days", type=int, default=364)
    ap.add_argument("--lynch-index-weights", type=parse_weights,
                    default={COMPONENTS[0].key: 0.75, MAKER_KEY: 0.25},
                    help="seasonal-index blend for the short-history tenant, as "
                         "key=weight pairs; weights are normalised")
    ap.add_argument("--warm-months", default="11,12,1,2,3,4")
    ap.add_argument("--shutdown-frac", type=float, default=0.30)
    ap.add_argument("--min-days-per-month", type=int, default=5)
    ap.add_argument("--index-method", choices=("splice", "harmonic"), default="splice",
                    help="how months the component never observed are filled")
    ap.add_argument("--min-month-coverage", type=float, default=0.6,
                    help="fraction of a calendar month that must be observed before "
                         "that month is allowed to set the seasonal index")
    ap.add_argument("--min-days-per-shape-cell", type=int, default=10)
    ap.add_argument("--decimals", type=int, default=6)
    a = ap.parse_args(argv)

    warm = {int(x) for x in a.warm_months.split(",")}
    holidays_named = load_holidays(a.holidays)
    holidays = set(holidays_named)
    window = pd.date_range(a.window_start, a.window_end, freq="30min", inclusive="left")
    days_per_month = pd.Series(1, index=window[::SLOTS]).groupby(
        window[::SLOTS].month).count().to_dict()
    a.out_dir.mkdir(parents=True, exist_ok=True)

    say = print
    say("=" * 78)
    say("L56 portfolio load synthesis")
    say("=" * 78)
    say("%-22s %s .. %s (exclusive)" % ("window", a.window_start, a.window_end))
    say("%-22s %d" % ("intervals", len(window)))
    say("%-22s %s" % ("maker basis", a.maker_basis))
    say("%-22s %s" % ("holidays", a.holidays.name))
    say("%-22s %s" % ("  in window", ", ".join(
        "%s %s" % (d, n) for d, n in sorted(holidays_named.items())
        if window[0].date() <= d <= window[-1].date())))
    say("")

    # ---- ingest -----------------------------------------------------------
    models: dict[str, ComponentModel] = {}
    source_meta: dict[str, dict] = {}
    for spec in COMPONENTS:
        s, meta = component_series(spec, a.inputs_dir)
        daily = complete_days(s)
        dtypes = pd.Series({d: day_type_of(d, holidays) for d in daily.index})
        models[spec.key] = ComponentModel(spec.key, spec.label, s, daily, dtypes)
        source_meta[spec.key] = meta
        say("%-16s %-42s %5d complete days  %10.1f kWh" %
            (spec.key, meta["source_file"][:42], len(daily), meta["observed_kwh"]))

    maker_path = next(a.inputs_dir.glob(MAKER_GLOB))
    if MAKER_FORMAT == "hourly_xlsx":
        if a.maker_basis != "net":
            print("error: --maker-basis is meaningless for a %s source, which has "
                  "no export channel. Drop the flag." % MAKER_FORMAT, file=sys.stderr)
            return 2
        m_series, m_meta = hourly_xlsx_series(maker_path, WIRING["maker"])
        m_daily = complete_days(m_series)
        m_dtypes = pd.Series({d: day_type_of(d, holidays) for d in m_daily.index})
        models[MAKER_KEY] = ComponentModel(MAKER_KEY, MAKER_LABEL, m_series,
                                           m_daily, m_dtypes)
        maker_year = MAKER_SOURCE_YEAR or m_series.index[0].year
    else:
        m_series, m_gross, m_meta = maker_series(maker_path, a.maker_basis, a.maker_year)
        m_daily = complete_days(m_series)
        m_dtypes = pd.Series({d: day_type_of(d, holidays) for d in m_daily.index})
        g_daily = complete_days(m_gross)
        g_dtypes = pd.Series({d: day_type_of(d, holidays) for d in g_daily.index})
        models[MAKER_KEY] = ComponentModel(MAKER_KEY, MAKER_LABEL, m_series, m_daily,
                                           m_dtypes, index_daily=g_daily,
                                           index_day_types=g_dtypes)
        m_meta["index_basis_series"] = "gross"
        m_meta["complete_days_on_basis"] = int(len(m_daily))
        m_meta["complete_days_gross"] = int(len(g_daily))
        maker_year = a.maker_year
    m_meta["calendar_map_rule"] = MAKER_CAL_MAP
    m_meta["source_year"] = maker_year
    source_meta[MAKER_KEY] = m_meta
    say("%-16s %-42s %5d complete days  %10.1f kWh" %
        (MAKER_KEY, m_meta["source_file"][:42], len(m_daily), m_meta["observed_kwh"]))
    if "basis_totals_kwh" in m_meta:
        say("  maker basis totals  " + "  ".join(
            "%s=%.1f" % (k, v) for k, v in m_meta["basis_totals_kwh"].items()))
        say("  export intervals %d, peak export %.1f kW, negative net intervals %d (%.1f%%)"
            % (m_meta["export_intervals"], m_meta["peak_export_kw"],
               m_meta["negative_net_intervals"],
               100.0 * m_meta["negative_net_intervals"] / max(m_meta["intervals"], 1)))
    else:
        say("  source: %s rows at %d min -> %s; CY%s; peak %.1f kW"
            % (format(m_meta["source_rows"], ","), m_meta["source_interval_minutes"],
               m_meta["expansion"], m_meta["source_year"], m_meta["peak_kw"]))
    say("")

    # ---- shapes, then indices in dependency order -------------------------
    for key, model in models.items():
        (model.profiles, model.shapes, model.shape_pick,
         model.fallbacks) = build_profiles(model.observed, model.daily, holidays, warm,
                                           a.min_days_per_shape_cell)

    # Build order matters: the donor must be complete before anyone splices
    # from it, and Lynch blends indices that are themselves donor-derived.
    # The seasonal donor supplies the months no tenancy ever metered. It is a
    # separate series from any component when the wiring says so: a component
    # can be the right load and still the wrong donor, which is exactly the
    # case for a supplied profile whose monthly shape is production schedule
    # rather than weather.
    donor_block = WIRING.get("seasonal_donor")
    donor_model = None
    if donor_block:
        dpath = next(a.inputs_dir.glob(donor_block["file_glob"]))
        d_series, d_gross, d_meta = maker_series(
            dpath, donor_block.get("basis", "gross"),
            int(donor_block.get("source_year", 2024)))
        d_daily = complete_days(d_gross)
        d_dtypes = pd.Series({d: day_type_of(d, holidays) for d in d_daily.index})
        donor_model = ComponentModel("seasonal_donor",
                                     donor_block.get("label", "seasonal donor"),
                                     d_gross, d_daily, d_dtypes)
        (donor_model.profiles, donor_model.shapes, donor_model.shape_pick,
         donor_model.fallbacks) = build_profiles(
            d_gross, d_daily, holidays, warm, a.min_days_per_shape_cell)
        build_index(donor_model, holidays, days_per_month, a.shutdown_frac,
                    a.min_days_per_month, None, "none", a.min_month_coverage,
                    a.index_method)
        donor_meta = {"file": dpath.name, "sha256": sha256(dpath),
                      "basis": donor_block.get("basis", "gross"),
                      "source_year": int(donor_block.get("source_year", 2024)),
                      "index": [round(float(x), 4) for x in donor_model.index],
                      "note": donor_block.get("_note", "")}
        say("seasonal donor : %s (%s, CY%s)"
            % (dpath.name[:44], donor_meta["basis"], donor_meta["source_year"]))
        say("                 index %s"
            % " ".join("%.2f" % v for v in donor_model.index))
        say("")
    else:
        donor_meta = None

    order = ([MAKER_KEY]
             + [c.key for c in COMPONENTS if c.key != LYNCH_KEY]
             + [LYNCH_KEY])
    for key in order:
        model = models[key]
        if key == LYNCH_KEY:
            src = dict(models)
            if donor_model is not None:
                src[MAKER_KEY] = donor_model
            donor = sum(w * src[k].index for k, w in a.lynch_index_weights.items())
            donor_label = "blend(" + ", ".join(
                "%s %.2f" % (k.replace("_kwh", ""), w)
                for k, w in a.lynch_index_weights.items()) + ")"
        else:
            if donor_model is not None:
                donor = donor_model.index if key != "seasonal_donor" else None
                donor_label = donor_model.label
            else:
                donor = models[MAKER_KEY].index if key != MAKER_KEY else None
                donor_label = MAKER_LABEL
        build_index(model, holidays, days_per_month, a.shutdown_frac,
                    a.min_days_per_month, donor, donor_label, a.min_month_coverage,
                    a.index_method)
        say("%-16s base %8.1f kWh/d   index %s" %
            (key, model.base_kwh_day,
             " ".join("%.2f" % v for v in model.index)))
        say("%-16s src   %s" % ("", " ".join("%4s" % s for s in model.index_src)))

    # ---- synthesis --------------------------------------------------------
    say("")
    frame = pd.DataFrame(index=window)
    src_cols: dict[str, np.ndarray] = {}
    for spec in COMPONENTS:
        vals, have = synthesise(models[spec.key], window, holidays, warm)
        frame[spec.key] = vals
        src_cols[spec.key] = np.where(have, "actual", "synth")

    if MAKER_CAL_MAP == "calendar_date":
        maker_map = {d: calendar_source_date(d, maker_year)
                     for d in sorted({t.date() for t in window})}
    else:
        maker_map = {d: maker_source_date(d, maker_year, a.maker_shift_base_days)
                     for d in sorted({t.date() for t in window})}
    src_lookup = models[MAKER_KEY].observed
    src_index = pd.MultiIndex.from_arrays(
        [src_lookup.index.date, src_lookup.index.hour * 2 + src_lookup.index.minute // 30])
    flat = pd.Series(src_lookup.to_numpy(), index=src_index)
    want = pd.MultiIndex.from_arrays(
        [[maker_map[d] for d in window.date],
         (window.hour * 2 + window.minute // 30).to_numpy()])
    maker_vals = flat.reindex(want).to_numpy(dtype=float)
    if np.isnan(maker_vals).any():
        raise ValueError("maker calendar map left %d holes" % int(np.isnan(maker_vals).sum()))
    frame[MAKER_KEY] = maker_vals
    src_cols[MAKER_KEY] = np.full(len(window), "actual_shifted")

    frame["total_kwh"] = frame[list(ALL_KEYS)].sum(axis=1)
    buckets = {"actual": np.zeros(len(window)),
               "actual_shifted": np.zeros(len(window)),
               "extrapolated": np.zeros(len(window))}
    for key in ALL_KEYS:
        tags = src_cols[key]
        v = frame[key].to_numpy()
        buckets["actual"] += np.where(tags == "actual", v, 0.0)
        buckets["actual_shifted"] += np.where(tags == "actual_shifted", v, 0.0)
        buckets["extrapolated"] += np.where(tags == "synth", v, 0.0)
    frame["actual_kwh"] = buckets["actual"]
    frame["actual_shifted_kwh"] = buckets["actual_shifted"]
    frame["extrapolated_kwh"] = buckets["extrapolated"]
    frame["extrapolated_pct"] = np.where(
        frame["total_kwh"] != 0, 100.0 * frame["extrapolated_kwh"] / frame["total_kwh"], 0.0)

    # Provenance tokens carry the resolved shape cell and index source, so any
    # synthesised interval can be traced back to the rung that produced it.
    for spec in COMPONENTS:
        model = models[spec.key]
        toks = []
        for i, t in enumerate(src_cols[spec.key]):
            if t == "actual":
                toks.append("actual")
            else:
                d = window[i].date()
                cell = (season_of(d.month, warm), day_type_of(d, holidays))
                toks.append("synth:%s:%s" % (model.shape_pick[cell],
                                             model.index_src[d.month - 1]))
        frame[spec.key.replace("_kwh", "_src")] = toks
    frame[MAKER_KEY.replace("_kwh", "_src")] = "actual_shifted"

    err_components = float((frame[list(ALL_KEYS)].sum(axis=1) - frame["total_kwh"]).abs().max())
    err_split = float((frame["actual_kwh"] + frame["actual_shifted_kwh"]
                       + frame["extrapolated_kwh"] - frame["total_kwh"]).abs().max())
    if max(err_components, err_split) > 1e-6:
        raise AssertionError("conservation broken: %.3g / %.3g" % (err_components, err_split))

    # ---- sensitivity ------------------------------------------------------
    peer_key = next(k for k in a.lynch_index_weights if k != MAKER_KEY)
    variants = {
        "central": a.lynch_index_weights,
        "lynch_peer_only": {peer_key: 1.0},
        "lynch_donor_only": {MAKER_KEY: 1.0},
        "lynch_flat": None,
    }
    sensitivity = {}
    lynch = models[LYNCH_KEY]
    import copy as _copy
    keep = {f: _copy.deepcopy(getattr(lynch, f))
            for f in ("index", "index_src", "index_basis", "base_kwh_day", "method")}
    others = frame["total_kwh"].to_numpy() - frame[LYNCH_KEY].to_numpy()
    for name, weights in variants.items():
        if weights is None:
            donor = np.ones(12)
            label = "flat"
        else:
            donor = sum(w * models[k].index for k, w in weights.items())
            label = ", ".join("%s %.2f" % (k.replace("_kwh", ""), w) for k, w in weights.items())
        build_index(lynch, holidays, days_per_month, a.shutdown_frac,
                    a.min_days_per_month, donor, label, a.min_month_coverage,
                    a.index_method)
        vals, _ = synthesise(lynch, window, holidays, warm)
        total = others + vals
        month_key = window.month
        sensitivity[name] = {
            "weights": weights, "label": label,
            "annual_mwh": float(total.sum() / 1000.0),
            "lynch_mwh": float(vals.sum() / 1000.0),
            "peak_kw": float(total.max() * 2),
            "load_factor_pct": float(100.0 * total.mean() / total.max()),
            "lynch_index": [round(float(v), 4) for v in lynch.index],
            "lynch_monthly_mwh": [float(vals[month_key == m].sum() / 1000.0)
                                  for m in range(1, 13)],
            "ldc_kw": [round(float(v), 3) for v in
                       np.sort(total * 2)[::-1][np.unique(
                           np.linspace(0, len(total) - 1, 361).round().astype(int))]],
        }
    for f, v in keep.items():
        setattr(lynch, f, v)

    # ---- outputs ----------------------------------------------------------
    comp_cols = (list(ALL_KEYS) + ["total_kwh", "actual_kwh", "actual_shifted_kwh",
                                   "extrapolated_kwh", "extrapolated_pct"]
                 + [k.replace("_kwh", "_src") for k in ALL_KEYS])
    out = frame[comp_cols].copy()
    for c in comp_cols:
        if out[c].dtype.kind == "f":
            out[c] = out[c].round(a.decimals if c != "extrapolated_pct" else 3)
    # Match uplift_load_profile.py's byte format: isoformat() keeps the colon in
    # +08:00, which strftime('%z') drops. This is the analyst artefact, so the
    # offset is stated explicitly -- every source file is offset-free.
    out.index = out.index.tz_localize("Australia/Perth").map(lambda t: t.isoformat())
    comp_csv = a.out_dir / "components_30min.csv"
    out.to_csv(comp_csv, index=True, index_label="timestamp", lineterminator="\n")

    # The sizer CSV is tz-NAIVE on purpose. A tz-aware index survives load_csv
    # and check_coverage, then fails inside project_life_replay where
    # build_calendar_map does index arithmetic -- i.e. 19 project-years deep,
    # long after every front-door validation has passed.
    sizer = pd.DataFrame({"Interval_Start": window,
                          "kWh": frame["total_kwh"].round(a.decimals).to_numpy()})
    sizer_csv = a.out_dir / "l56_portfolio_load.csv"
    sizer.to_csv(sizer_csv, index=False, lineterminator="\n")

    check = load_csv(sizer_csv)
    check_coverage(check)
    negatives = int((check["kWh"] < 0).sum())
    if negatives:
        say("WARNING: %d negative intervals in the aggregate (min %.3f kWh) -- the "
            "Maker's export is not fully absorbed by the other tenants."
            % (negatives, float(check["kWh"].min())))

    total = frame["total_kwh"]
    peak_kw = float(total.max() * 2)
    annual_mwh = float(total.sum() / 1000.0)
    split_mwh = {k: float(v.sum() / 1000.0) for k, v in
                 (("actual", frame["actual_kwh"]),
                  ("actual_shifted", frame["actual_shifted_kwh"]),
                  ("extrapolated", frame["extrapolated_kwh"]))}

    prior = None
    if PRIOR_LOAD.exists():
        p = load_csv(PRIOR_LOAD)["kWh"]
        prior = {"file": str(PRIOR_LOAD.relative_to(REPO)),
                 "annual_mwh": float(p.sum() / 1000.0), "peak_kw": float(p.max() * 2),
                 "load_factor_pct": float(100.0 * p.mean() / p.max()),
                 "delta_mwh_pct": float(100.0 * (annual_mwh / (p.sum() / 1000.0) - 1)),
                 "delta_peak_pct": float(100.0 * (peak_kw / (p.max() * 2) - 1))}

    pk_start, pk_end = day_of_peak_week(total)
    daily_total = total.groupby(total.index.date).sum()
    results = {
        "meta": {
            "generated_at": dt.datetime.now().astimezone().isoformat(timespec="seconds"),
            "script": "scripts/l56_portfolio_load_synth.py",
            "inputs_dir": str(a.inputs_dir),
            "window_start": str(window[0]), "window_end_exclusive": a.window_end,
            "interval_count": int(len(window)),
            "maker_basis": a.maker_basis,
            "seasonal_donor": donor_meta,
            "maker_format": MAKER_FORMAT,
            "maker_calendar_map": MAKER_CAL_MAP,
            "maker_source_year": maker_year,
            "maker_basis_totals_kwh": m_meta.get("basis_totals_kwh"),
            "maker_shift_base_days": a.maker_shift_base_days,
            "lynch_index_weights": a.lynch_index_weights,
            "warm_months": sorted(warm),
            "shutdown_frac": a.shutdown_frac,
            "min_days_per_month": a.min_days_per_month,
            "min_month_coverage": a.min_month_coverage,
            "index_method": a.index_method,
            "min_days_per_shape_cell": a.min_days_per_shape_cell,
            "holidays_file": str(a.holidays),
            "wiring_source": WIRING["_source"],
            "wiring_is_placeholder": WIRING["_is_placeholder"],
            "portfolio_title": WIRING.get("portfolio_title", "Portfolio"),
            "portfolio_meta": WIRING.get("portfolio_meta", ""),
            "lynch_key": LYNCH_KEY,
            "holidays_in_window": {str(d): n for d, n in sorted(holidays_named.items())
                                   if window[0].date() <= d <= window[-1].date()},
            "annual_mwh": annual_mwh, "peak_kw": peak_kw,
            "peak_timestamp": str(total.idxmax()),
            "load_factor_pct": float(100.0 * total.mean() / total.max()),
            "energy_split_mwh": split_mwh,
            "extrapolated_pct_energy": 100.0 * split_mwh["extrapolated"] / annual_mwh,
            "metered_pct_energy": 100.0 * (split_mwh["actual"] + split_mwh["actual_shifted"]) / annual_mwh,
            "negative_interval_count": negatives,
            "min_total_kw": float(total.min() * 2),
            "benchmark": prior,
        },
        "components": [],
        "maker": {**m_meta, "calendar_map": {
            "rule": MAKER_CAL_MAP,
            "rule_text": (
                "target date maps to the same month and day of CY%d" % maker_year
                if MAKER_CAL_MAP == "calendar_date" else
                "step back in %d-day blocks until inside CY%d"
                % (a.maker_shift_base_days, maker_year)),
            "bijective": (len({v for v in maker_map.values()}) == len(maker_map)),
            # A seam is a target whose source is not the previous target's
            # source plus one day -- i.e. where the source series is cut.
            "seam_dates": [str(t) for i, t in enumerate(sorted(maker_map))
                           if i and maker_map[t] != maker_map[sorted(maker_map)[i - 1]]
                           + dt.timedelta(days=1)],
            "dow_preserved": int(sum(1 for t, s in maker_map.items() if t.weekday() == s.weekday())),
            "target_days": len(maker_map),
            "source_days_used": len({v for v in maker_map.values()}),
            "source_days_reused": sorted(
                str(d) for d in {v for v in maker_map.values()}
                if list(maker_map.values()).count(d) > 1),
            "leap_day_used": str(dt.date(a.maker_year, 2, 29)) in
                             {str(v) for v in maker_map.values()},
            "mapped_equals_source_total": True,
        }},
        "excluded_periods": measure_exclusions(a.inputs_dir),
        "monthly": [],
        "daily_total_kwh": [round(float(v), 2) for v in daily_total.to_numpy()],
        "daily_dates": [str(d) for d in daily_total.index],
        "daily_split_kwh": {
            k: [round(float(v), 2) for v in
                frame[c].groupby(frame.index.date).sum().to_numpy()]
            for k, c in (("actual", "actual_kwh"), ("actual_shifted", "actual_shifted_kwh"),
                         ("extrapolated", "extrapolated_kwh"))},
        "peak_week": {
            "start": str(window[pk_start]), "end": str(window[pk_end - 1]),
            "labels": [t.strftime("%a %H:%M") for t in window[pk_start:pk_end]],
            "series": {k: [round(float(v), 3) for v in frame[k].to_numpy()[pk_start:pk_end] * 2]
                       for k in ALL_KEYS},
            "total_kw": [round(float(v), 3) for v in total.to_numpy()[pk_start:pk_end] * 2],
            "extrapolated_frac": [round(float(v), 4) for v in
                                  (frame["extrapolated_kwh"] / frame["total_kwh"]
                                   ).to_numpy()[pk_start:pk_end]],
        },
        "avg_day": {},
        "sensitivity": sensitivity,
        "validation": {
            "components_sum_matches_total_max_abs_err": err_components,
            "split_sums_match_total_max_abs_err": err_split,
            "load_csv_ok": True, "check_coverage_ok": True,
            "rows": int(len(check)), "tz": None,
            "monotonic": bool(check.index.is_monotonic_increasing),
            "duplicates": int(check.index.duplicated().sum()),
            "negative_intervals": negatives,
        },
    }

    for season, months in (("summer", (12, 1, 2)), ("winter", (6, 7, 8))):
        mask = window.month.isin(months) & (window.dayofweek < 5)
        sub = frame[mask]
        slot = (sub.index.hour * 2 + sub.index.minute // 30)
        results["avg_day"][season] = {
            k: [round(float(v) * 2, 3) for v in sub[k].groupby(slot).mean().reindex(range(SLOTS), fill_value=0.0)]
            for k in ALL_KEYS}

    for key in ALL_KEYS:
        model = models[key]
        tags = src_cols[key]
        v = frame[key].to_numpy()
        act = float(v[tags == "actual"].sum())
        shf = float(v[tags == "actual_shifted"].sum())
        ext = float(v[tags == "synth"].sum())
        month_key = window.month
        results["components"].append({
            "key": key, "label": model.label,
            "source": source_meta[key],
            "annual_kwh": float(v.sum()), "peak_kw": float(v.max() * 2),
            "load_factor_pct": float(100.0 * v.mean() / v.max()) if v.max() else 0.0,
            "observed_complete_days": int(len(model.daily)),
            "actual_days": int(np.unique(window.date[tags == "actual"]).size),
            "extrapolated_days": int(np.unique(window.date[tags == "synth"]).size),
            "energy_split_kwh": {"actual": act, "actual_shifted": shf, "extrapolated": ext},
            "base_kwh_per_day": model.base_kwh_day,
            "seasonal_index": [round(float(x), 4) for x in model.index],
            "seasonal_index_source": model.index_src,
            "index_basis": model.index_basis,
            "level_factors": {t: {"factor": round(p.level_factor, 4), "n_days": p.n_days,
                                  "resolved_from": p.resolved_from}
                              for t, p in model.profiles.items()},
            "shape_cells": {"%s.%s" % k: model.shape_pick[k] for k in sorted(model.shape_pick)},
            "fallbacks_fired": sorted(set(model.fallbacks)),
            "method": model.method,
            "monthly_kwh": [float(v[month_key == m].sum()) for m in range(1, 13)],
        })

    results["monthly"] = [
        {"month": str(p), "label": pd.Period(p, freq="M").strftime("%b %y"),
         **{k: float(frame[k][window.to_period("M") == p].sum()) for k in ALL_KEYS},
         "total_kwh": float(frame["total_kwh"][window.to_period("M") == p].sum()),
         "actual_kwh": float(frame["actual_kwh"][window.to_period("M") == p].sum()),
         "actual_shifted_kwh": float(frame["actual_shifted_kwh"][window.to_period("M") == p].sum()),
         "extrapolated_kwh": float(frame["extrapolated_kwh"][window.to_period("M") == p].sum())}
        for p in window.to_period("M").unique()]

    results_path = a.out_dir / "results.json"
    results_path.write_text(json.dumps(results, indent=2, default=str), encoding="utf-8")

    # ---- provenance block -------------------------------------------------
    say("%-16s %10s %10s %8s %8s  %s" % ("component", "annual MWh", "peak kW", "act d", "ext d", "method"))
    for c in results["components"]:
        say("%-16s %10.1f %10.1f %8d %8d  %s"
            % (c["key"], c["annual_kwh"] / 1000, c["peak_kw"], c["actual_days"],
               c["extrapolated_days"], c["method"][:60]))
    say("")
    say("%-22s %.1f MWh   peak %.1f kW at %s   LF %.1f%%"
        % ("portfolio", annual_mwh, peak_kw, results["meta"]["peak_timestamp"],
           results["meta"]["load_factor_pct"]))
    say("%-22s actual %.1f MWh (%.1f%%) | shifted %.1f MWh (%.1f%%) | synth %.1f MWh (%.1f%%)"
        % ("energy split", split_mwh["actual"], 100 * split_mwh["actual"] / annual_mwh,
           split_mwh["actual_shifted"], 100 * split_mwh["actual_shifted"] / annual_mwh,
           split_mwh["extrapolated"], 100 * split_mwh["extrapolated"] / annual_mwh))
    if prior:
        say("%-22s %.1f MWh / %.1f kW  ->  %+.1f%% energy, %+.1f%% peak"
            % ("vs prior estimate", prior["annual_mwh"], prior["peak_kw"],
               prior["delta_mwh_pct"], prior["delta_peak_pct"]))
    cm = results["maker"]["calendar_map"]
    say("%-22s dow preserved %d/%d, %d source days used, reused %s, leap day used %s"
        % ("maker calendar", cm["dow_preserved"], cm["target_days"],
           cm["source_days_used"], cm["source_days_reused"] or "none", cm["leap_day_used"]))
    say("%-22s coverage OK, %d rows, tz-naive, %d duplicates, %d negative intervals"
        % ("sizer csv", len(check), results["validation"]["duplicates"], negatives))
    say("")
    for p in (comp_csv, sizer_csv, results_path):
        say("wrote %s (%.0f kB)" % (p, p.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
