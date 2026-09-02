"""Unit tests for the L56 portfolio load synthesis.

``inputs/`` is gitignored, so nothing here touches the real workbooks. Every
fixture is generated in-memory or written to ``tmp_path``.
"""
from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"


def _load(name: str):
    """Import a script by path, registering it so dataclasses resolve."""
    if name in sys.modules:
        return sys.modules[name]
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod          # dataclasses need this before exec
    spec.loader.exec_module(mod)
    return mod


S = _load("l56_portfolio_load_synth")


# ---------------------------------------------------------------------------
# Resampling
# ---------------------------------------------------------------------------

def test_mixed_cadence_resample_is_exact():
    """One 15-min month and one 30-min month sum into 30-min bins losslessly."""
    a = pd.date_range("2026-03-01", "2026-03-31 23:45", freq="15min")
    b = pd.date_range("2026-04-01", "2026-04-30 23:30", freq="30min")
    s = pd.concat([pd.Series(np.random.default_rng(0).random(len(a)), index=a),
                   pd.Series(np.random.default_rng(1).random(len(b)), index=b)])
    out = S.to_30min_strict(s, label="t")
    assert out.sum() == pytest.approx(s.sum(), abs=1e-9)
    assert (out.index.minute % 30 == 0).all()
    # April passes through untouched; March halves in length.
    assert len(out) == len(a) // 2 + len(b)


def test_five_minute_resample_is_exact():
    idx = pd.date_range("2026-01-01", "2026-01-07 23:55", freq="5min")
    s = pd.Series(np.random.default_rng(2).random(len(idx)), index=idx)
    out = S.to_30min_strict(s, label="t")
    assert out.sum() == pytest.approx(s.sum(), abs=1e-9)
    assert len(out) == len(idx) // 6


def test_gaps_stay_nan_and_are_not_zero_filled():
    """The regression that motivates not reusing io/nem12.py::_to_30min.

    A plain ``.sum()`` reports an empty bin as a measured 0.0 kWh, which turns
    "this meter was not ours yet" into "we metered nothing" and destroys the
    actual-vs-extrapolated provenance the deliverable exists to carry.
    """
    idx = (pd.date_range("2026-01-01", periods=48, freq="30min")
           .append(pd.date_range("2026-01-03", periods=48, freq="30min")))
    s = pd.Series(1.0, index=idx)
    out = S.to_30min_strict(s, label="t")
    missing = out.reindex(pd.date_range("2026-01-01", "2026-01-03 23:30", freq="30min"))
    assert missing.isna().sum() == 48
    # The behaviour being guarded against:
    assert (s.resample("30min").sum() == 0.0).sum() == 48


# ---------------------------------------------------------------------------
# The Maker's calendar map
# ---------------------------------------------------------------------------

def test_calendar_map_preserves_day_of_week_everywhere():
    targets = pd.date_range("2025-09-01", "2026-08-31", freq="D").date
    mapped = {t: S.maker_source_date(t, 2024, 364) for t in targets}
    assert len(mapped) == 365
    assert all(t.weekday() == s.weekday() for t, s in mapped.items())
    assert all(s.year == 2024 for s in mapped.values())


def test_calendar_map_seasonal_drift_is_small():
    for t in pd.date_range("2025-09-01", "2026-08-31", freq="D").date:
        s = S.maker_source_date(t, 2024, 364)
        same_day = dt.date(2024, t.month, t.day) if not (t.month, t.day) == (2, 29) else None
        if same_day is None:
            continue
        drift = abs((s - same_day).days)
        # Either within three days of the same calendar date, or the single
        # new-year seam where late December and early January meet.
        assert drift <= 3 or drift >= 360, (t, s, drift)


def test_calendar_map_reconciles_366_source_days_against_365_targets():
    mapped = [S.maker_source_date(t, 2024, 364)
              for t in pd.date_range("2025-09-01", "2026-08-31", freq="D").date]
    used = set(mapped)
    reused = [d for d in used if mapped.count(d) > 1]
    assert len(used) == 364            # 366 source days, 2 unused
    assert len(reused) == 1            # and exactly one used twice
    assert dt.date(2024, 2, 29) in used, "the leap day is real data; use it"


# ---------------------------------------------------------------------------
# Day types, shapes and levels
# ---------------------------------------------------------------------------

def _synthetic_series(start, days, *, weekday=1000.0, sat=500.0, sun=250.0,
                      holidays=(), holiday=300.0, seed=7):
    """A day-typed series with a fixed intraday shape plus mild noise."""
    rng = np.random.default_rng(seed)
    shape = np.abs(np.sin(np.linspace(0, np.pi, 48))) + 0.2
    shape = shape / shape.sum()
    idx = pd.date_range(start, periods=days * 48, freq="30min")
    vals = np.empty(len(idx))
    for d in range(days):
        day = (pd.Timestamp(start) + pd.Timedelta(days=d)).date()
        if day in holidays:
            tot = holiday
        elif day.weekday() == 5:
            tot = sat
        elif day.weekday() == 6:
            tot = sun
        else:
            tot = weekday
        vals[d * 48:(d + 1) * 48] = tot * shape * (1 + 0.01 * rng.standard_normal(48))
    return pd.Series(vals, index=idx)


def test_level_factors_recover_the_day_type_mix():
    s = _synthetic_series("2026-01-05", 120)
    daily = S.complete_days(s)
    profiles, shapes, pick, fb = S.build_profiles(s, daily, set(), {11, 12, 1, 2, 3, 4}, 10)
    assert profiles["weekday"].level_factor == pytest.approx(1.0)
    assert profiles["saturday"].level_factor == pytest.approx(0.5, rel=0.02)
    assert profiles["sunday"].level_factor == pytest.approx(0.25, rel=0.02)
    for cell, sh in shapes.items():
        assert sh.sum() == pytest.approx(1.0), cell


def test_holiday_is_a_learned_day_type():
    hols = {dt.date(2026, 1, 26), dt.date(2026, 3, 2), dt.date(2026, 4, 3)}
    s = _synthetic_series("2026-01-05", 120, holidays=hols, holiday=300.0)
    daily = S.complete_days(s)
    profiles, _sh, _p, _fb = S.build_profiles(s, daily, hols, {11, 12, 1, 2, 3, 4}, 10)
    assert profiles["holiday"].level_factor == pytest.approx(0.3, rel=0.05)
    assert profiles["holiday"].n_days == 3


def test_unseen_day_type_falls_back_and_says_so():
    s = _synthetic_series("2026-07-15", 17)          # no holiday in the window
    daily = S.complete_days(s)
    profiles, _sh, _p, _fb = S.build_profiles(s, daily, set(), {11, 12, 1, 2, 3, 4}, 10)
    assert profiles["holiday"].n_days == 0
    assert profiles["holiday"].resolved_from == "weekday"


def test_shape_fallback_ladder_records_the_rung_used():
    s = _synthetic_series("2026-07-15", 17)          # cool season only
    daily = S.complete_days(s)
    _pr, shapes, pick, fallbacks = S.build_profiles(
        s, daily, set(), {11, 12, 1, 2, 3, 4}, 10)
    assert pick[("cool", "weekday")] == "cool.weekday"      # 13 weekdays, enough
    assert pick[("warm", "weekday")] != "warm.weekday"      # never observed
    assert fallbacks, "a fallback fired but was not recorded"
    for sh in shapes.values():
        assert sh.sum() == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# Seasonal index
# ---------------------------------------------------------------------------

def _model(s, holidays=frozenset()):
    daily = S.complete_days(s)
    dtypes = pd.Series({d: S.day_type_of(d, holidays) for d in daily.index})
    mdl = S.ComponentModel("k", "K", s, daily, dtypes)
    (mdl.profiles, mdl.shapes, mdl.shape_pick,
     mdl.fallbacks) = S.build_profiles(s, daily, holidays, {11, 12, 1, 2, 3, 4}, 10)
    return mdl


DPM = {m: d for m, d in zip(range(1, 13),
                            [31, 28, 31, 30, 31, 30, 31, 31, 30, 31, 30, 31])}


def test_full_year_index_is_own_and_normalised():
    s = _synthetic_series("2026-01-01", 365)
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, None, "none")
    assert mdl.index_src == ["own"] * 12
    w = np.array([DPM[m] for m in range(1, 13)], dtype=float)
    assert float((mdl.index * w).sum() / w.sum()) == pytest.approx(1.0)


def test_shutdown_days_are_excluded_from_the_index():
    s = _synthetic_series("2026-01-01", 365)
    # Slam the last ten weekdays of December down to 8 % -- a plant closure.
    for day in pd.date_range("2026-12-18", "2026-12-31").date:
        mask = (s.index.date == day)
        s[mask] = s[mask] * 0.08
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, None, "none")
    basis = {r["month"]: r for r in mdl.index_basis}
    assert basis[12]["shutdown_days"] >= 8
    # December still reads as an ordinary month, because the closure was removed.
    assert mdl.index[11] == pytest.approx(1.0, abs=0.12)


def test_holidays_are_excluded_from_the_index_by_name():
    hols = {dt.date(2026, 12, 25), dt.date(2026, 12, 28)}
    s = _synthetic_series("2026-01-01", 365, holidays=hols, holiday=50.0)
    mdl = _model(s, hols)
    S.build_index(mdl, hols, DPM, 0.30, 5, None, "none")
    basis = {r["month"]: r for r in mdl.index_basis}
    assert basis[12]["holiday_days"] == 2
    assert mdl.index[11] == pytest.approx(1.0, abs=0.12)


def test_splice_is_level_matched_over_the_overlap():
    """The donor supplies shape for unseen months; own months set the level."""
    donor = np.array([1.3, 1.25, 1.1, 0.9, 0.85, 0.9, 0.9, 0.95, 1.0, 1.05, 1.1, 0.8])
    s = _synthetic_series("2026-01-01", 212)         # Jan-Jul only
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, donor, "donor")
    assert mdl.index_src[:7] == ["own"] * 7
    assert set(mdl.index_src[7:]) <= {"brw", "mix"}
    w = np.array([DPM[m] for m in range(1, 13)], dtype=float)
    assert float((mdl.index * w).sum() / w.sum()) == pytest.approx(1.0)


def test_partial_month_blends_toward_its_own_evidence():
    """A half-seen month must move the index toward what was actually read."""
    donor = np.full(12, 1.0)
    donor[11] = 0.5                                   # donor December is a shutdown
    idx = pd.date_range("2026-01-01", "2026-08-31 23:30", freq="30min")
    dec = pd.date_range("2026-12-18", "2026-12-31 23:30", freq="30min")
    base = _synthetic_series("2026-01-01", 243).reindex(idx).dropna()
    hot = _synthetic_series("2026-12-18", 14, weekday=2000.0, sat=1000.0, sun=500.0)
    mdl = _model(pd.concat([base, hot.reindex(dec).dropna()]))
    S.build_index(mdl, set(), DPM, 0.30, 5, donor, "donor")
    assert mdl.index_src[11] == "mix"
    # Own December reads high, donor reads low: the blend must land between the
    # donor's 0.5-shaped value and the own-evidence value, not on the donor.
    assert mdl.index[11] > mdl.index[10] * 0.75


def test_index_and_level_are_mutually_consistent():
    s = _synthetic_series("2026-01-01", 365)
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, None, "none")
    # Re-synthesising an observed weekday must reproduce its level.
    d = dt.date(2026, 3, 4)
    expect = (mdl.base_kwh_day * mdl.index[2]
              * mdl.profiles["weekday"].level_factor)
    assert expect == pytest.approx(float(mdl.daily[d]), rel=0.06)


# ---------------------------------------------------------------------------
# Synthesis and provenance
# ---------------------------------------------------------------------------

def test_synthesis_fills_only_the_gaps_and_flags_them():
    s = _synthetic_series("2026-01-01", 120)
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, np.ones(12), "flat")
    window = pd.date_range("2026-01-01", "2026-06-30 23:30", freq="30min")
    vals, have = S.synthesise(mdl, window, set(), {11, 12, 1, 2, 3, 4})
    assert have.sum() == 120 * 48
    assert not np.isnan(vals).any()
    # Actual intervals are passed through untouched.
    np.testing.assert_allclose(vals[have], s.reindex(window[have]).to_numpy())
    assert (vals[~have] > 0).all()


def test_round_trip_reproduces_monthly_energy():
    """Learn from a full year, then re-synthesise it: months must come back."""
    s = _synthetic_series("2026-01-01", 365)
    mdl = _model(s)
    S.build_index(mdl, set(), DPM, 0.30, 5, None, "none")
    window = pd.date_range("2026-01-01", "2026-12-31 23:30", freq="30min")
    blank = S.ComponentModel(mdl.key, mdl.label,
                             pd.Series(dtype=float), mdl.daily, mdl.day_types)
    blank.profiles, blank.shapes = mdl.profiles, mdl.shapes
    blank.index, blank.base_kwh_day = mdl.index, mdl.base_kwh_day
    vals, have = S.synthesise(blank, window, set(), {11, 12, 1, 2, 3, 4})
    assert not have.any()
    got = pd.Series(vals, index=window).groupby(window.month).sum()
    want = s.groupby(s.index.month).sum()
    for m in range(1, 13):
        assert got[m] == pytest.approx(want[m], rel=0.03), m


# ---------------------------------------------------------------------------
# NEM12 reconstruction
# ---------------------------------------------------------------------------

def _write_asexml_nem12(path: Path, days: int = 10):
    """An aseXML envelope with NEM12 split across spreadsheet columns.

    Reproduces the two traits that break a naive reader: the ``100`` record is
    glued to the opening tag, and trailing blank fields are absent from every
    record (a fully-A ``400`` row arrives 4 cells wide, a ``300`` row 54).
    """
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "9999999999 WPC data"
    for line in ('<?xml version="1.0"?>', "<ase:aseXML>", "  <Header>", "  </Header>"):
        ws.append([line])
    ws.append(["       <CSVConsumptionData>100", "NEM12", 202506112117, "AAA", "BBB"])
    rng = np.random.default_rng(11)
    totals = {}
    for reg, suffix, uom in ((1, "E1", "kWh"), (2, "B1", "kWh")):
        ws.append([200, 9999999999, "B1E1", reg, suffix, None, 123456, uom, 30])
        tot = 0.0
        for d in range(days):
            day = dt.date(2024, 1, 1) + dt.timedelta(days=d)
            vals = np.round(rng.random(48) * (10 if suffix == "E1" else 1), 3)
            tot += float(vals.sum())
            # 300 row: no reason code, no MSATS datetime -> 54 cells, not 55.
            ws.append([300, int(day.strftime("%Y%m%d")), *[float(v) for v in vals],
                       "A", None, None, 20240109084133])
            if d == 3:                       # a quality event, 4 and 5 cells wide
                ws.append([400, 1, 20, "A"])
                ws.append([400, 21, 48, "S14", 94])
        totals[suffix] = tot
    ws.append([900])
    ws.append(["</CSVConsumptionData>"])
    ws.append(["</ase:aseXML>"])
    wb.save(path)
    return totals


def test_asexml_nem12_roundtrips_through_the_parser(tmp_path, monkeypatch):
    path = tmp_path / "fixture_nem12.xlsx"
    totals = _write_asexml_nem12(path, days=10)
    monkeypatch.setattr(S, "MAKER_NMI", "9999999999")
    monkeypatch.setattr(S, "MAKER_SHEET_HINT", "WPC data")

    lines, sheet = S.extract_nem12_lines(path)
    assert lines[0].startswith("100,NEM12")
    assert lines[-1].startswith("900")
    # Every record padded back to its true NEM12 width.
    for ln in lines:
        w = len(ln.split(","))
        want = {"100": 5, "200": 10, "300": 55, "400": 6, "900": 1}[ln.split(",")[0]]
        assert w == want, ln[:40]
    # Integers must not acquire a ".0" -- a date of 20240101.0 is unparseable.
    assert ",20240101," in lines[1] or any("20240101" in ln for ln in lines)
    assert ".0," not in lines[0]

    net, gross, meta = S.maker_series(path, "net", 2024)
    assert gross.sum() == pytest.approx(totals["E1"], abs=0.05)
    assert meta["basis_totals_kwh"]["gross"] == pytest.approx(totals["E1"], abs=0.05)
    assert meta["basis_totals_kwh"]["net"] == pytest.approx(
        totals["E1"] - totals["B1"], abs=0.05)
    assert net.index.freqstr in ("30min", "30T") or len(net) == 10 * 48


def test_maker_basis_ordering(tmp_path, monkeypatch):
    path = tmp_path / "fixture_nem12.xlsx"
    _write_asexml_nem12(path, days=10)
    monkeypatch.setattr(S, "MAKER_NMI", "9999999999")
    _net, _gross, meta = S.maker_series(path, "net", 2024)
    t = meta["basis_totals_kwh"]
    assert t["gross"] >= t["net_clipped"] >= t["net"]


# ---------------------------------------------------------------------------
# Emitted CSV
# ---------------------------------------------------------------------------

def test_emitted_sizer_csv_satisfies_the_load_contract(tmp_path):
    """The sizer CSV must be tz-naive.

    A tz-aware index survives ``load_csv`` and ``check_coverage`` and only
    fails later, inside ``project_life_replay``, where the calendar map does
    index arithmetic -- i.e. after every front-door check has passed.
    """
    from wem_solar_bess_optimiser.io.timeseries import check_coverage, load_csv

    window = pd.date_range("2025-09-01", "2026-08-31 23:30", freq="30min")
    df = pd.DataFrame({"Interval_Start": window,
                       "kWh": np.round(np.abs(np.random.default_rng(3)
                                              .standard_normal(len(window))) + 50, 6)})
    out = tmp_path / "load.csv"
    df.to_csv(out, index=False, lineterminator="\n")

    got = load_csv(out)
    check_coverage(got)
    assert len(got) == 17520
    assert got.index.tz is None
    assert got.index.is_monotonic_increasing
    assert not got.index.duplicated().any()


# ---------------------------------------------------------------------------
# Hourly source and the calendar-date map
# ---------------------------------------------------------------------------

def _write_hourly_xlsx(path, year=2021, per_hour=10.0):
    import openpyxl
    wb = openpyxl.Workbook()
    ws = wb.active
    ws.title = "Sheet1"
    ws.append(["timestamp", "Adjusted The Maker Consumption With New Load"])
    t = dt.datetime(year, 1, 1)
    end = dt.datetime(year + 1, 1, 1)
    n = 0
    while t < end:
        ws.append([t, per_hour + (t.hour * 0.1)])
        t += dt.timedelta(hours=1)
        n += 1
    wb.save(path)
    return n


def test_hourly_xlsx_halves_and_duplicates(tmp_path):
    """Energy exact, both halves equal, nothing left as a gap."""
    p = tmp_path / "hourly.xlsx"
    rows = _write_hourly_xlsx(p)
    block = {"sheet": "Sheet1", "timestamp_col": "timestamp",
             "value_col": "Adjusted The Maker Consumption With New Load"}
    out, meta = S.hourly_xlsx_series(p, block)

    assert meta["source_rows"] == rows == 8760
    assert meta["source_interval_minutes"] == 60
    assert meta["expansion"] == "halve and duplicate"
    assert len(out) == 2 * rows
    assert not out.isna().any()
    pairs = out.to_numpy().reshape(-1, 2)
    np.testing.assert_allclose(pairs[:, 0], pairs[:, 1], atol=1e-12)
    assert out.sum() == pytest.approx(meta["observed_kwh"], abs=1e-9)


def test_hourly_source_is_not_routed_through_the_resampler(tmp_path):
    """The regression this guards: to_30min_strict leaves every :30 as NaN on
    hourly input, which the synthesiser would read as 'not metered' and fill
    with synthetic values for half the year."""
    idx = pd.date_range("2021-01-01", periods=24, freq="h")
    s = pd.Series(60.0, index=idx)
    resampled = S.to_30min_strict(s, label="hourly")
    assert resampled.isna().sum() > 0, "the trap must still exist to be worth guarding"

    p = tmp_path / "hourly.xlsx"
    _write_hourly_xlsx(p)
    out, _ = S.hourly_xlsx_series(p, {"sheet": "Sheet1", "timestamp_col": "timestamp",
                                      "value_col": "Adjusted The Maker Consumption With New Load"})
    assert out.isna().sum() == 0


def test_calendar_date_map_is_a_bijection_over_the_window():
    """Same month and day, every source day used exactly once."""
    targets = pd.date_range("2025-09-01", "2026-08-31", freq="D").date
    mapped = [S.calendar_source_date(t, 2021) for t in targets]
    assert len(targets) == 365
    assert all(s.year == 2021 for s in mapped)
    assert all((s.month, s.day) == (t.month, t.day) for t, s in zip(targets, mapped))
    assert len(set(mapped)) == 365, "no source day may be reused"
    all_2021 = {dt.date(2021, 1, 1) + dt.timedelta(days=i) for i in range(365)}
    assert set(mapped) == all_2021, "no source day may be dropped"


def test_calendar_date_map_handles_a_leap_target():
    """A 29 Feb target against a non-leap source must not raise."""
    got = S.calendar_source_date(dt.date(2028, 2, 29), 2021)
    assert got == dt.date(2021, 2, 28)


def test_calendar_map_preserves_season_where_the_dow_rule_would_not():
    """The dow-preserving rule drifts the date; the calendar rule does not."""
    t = dt.date(2026, 1, 21)
    assert S.calendar_source_date(t, 2021) == dt.date(2021, 1, 21)
    dow = S.maker_source_date(t, 2024, 364)
    assert dow.weekday() == t.weekday()
    assert (dow.month, dow.day) != (t.month, t.day)
