"""Step 3 acceptance — §3.5."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.io.nem12 import parse_nem12, net_from_nmi
from wem_solar_bess_optimiser.io.timeseries import (
    check_coverage,
    load_csv,
    select_most_recent_12_months,
)

FIX = Path(__file__).parent.parent / "fixtures"


def test_nem12_parses_and_sums_match():
    blocks = parse_nem12(FIX / "nem12_sample.dat")
    key = ("12345678901", "E1")
    assert key in blocks
    df = blocks[key]
    # 7 days × 48 intervals × 0.5 kWh = 168 kWh
    assert df["kWh"].sum() == pytest.approx(168.0, abs=1e-3)
    # All intervals tz-naive, 30-min spacing.
    assert df.index.tz is None
    diffs = df.index.to_series().diff().dropna().unique()
    assert len(diffs) == 1
    assert pd.Timedelta(diffs[0]) == pd.Timedelta(minutes=30)


def test_csv_loader_happy_path():
    df = load_csv(FIX / "sample_load_12mo.csv")
    assert "kWh" in df.columns
    assert df.index.is_monotonic_increasing
    check_coverage(df)  # should pass for 12mo


def test_csv_rejects_10_month_sample():
    df = load_csv(FIX / "sample_load_10mo.csv")
    with pytest.raises(ValueError, match="at least 12 months"):
        check_coverage(df)


def test_csv_13_months_selects_recent_12():
    df = load_csv(FIX / "sample_load_13mo.csv")
    sel = select_most_recent_12_months(df)
    span_days = (sel.index.max() - sel.index.min()).days
    assert 360 <= span_days <= 372  # ~12 months
    assert sel.index.max() == df.index.max()  # ends at file end


def test_net_load_E1_minus_B1():
    # Synthesise: monkeypatch parse_nem12 result with B1 present
    import pandas as pd

    idx = pd.date_range("2024-01-01", periods=48, freq="30min")
    e1 = pd.DataFrame({"kWh": [1.0] * 48}, index=idx)
    b1 = pd.DataFrame({"kWh": [0.2] * 48}, index=idx)
    blocks = {("X", "E1"): e1, ("X", "B1"): b1}
    net = net_from_nmi(blocks, "X")
    assert net["kWh"].sum() == pytest.approx(48 * 0.8, abs=1e-6)
