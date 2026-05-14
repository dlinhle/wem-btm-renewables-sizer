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


def test_net_load_T_channel_used_directly_for_kVAh_import(caplog):
    """T* is measured apparent (kVAh) — surfaced as kVAh_import, no warning."""
    import logging
    idx = pd.date_range("2024-01-01", periods=4, freq="30min")
    e2 = pd.DataFrame({"kWh": [3.0] * 4}, index=idx)
    q2 = pd.DataFrame({"kWh": [4.0] * 4}, index=idx)   # 3-4-5 triangle (derived kVAh would be 5)
    t2 = pd.DataFrame({"kWh": [7.5] * 4}, index=idx)   # measured ≠ derived
    blocks = {("X", "E2"): e2, ("X", "Q2"): q2, ("X", "T2"): t2}
    with caplog.at_level(logging.WARNING, logger="wem_solar_bess_optimiser.io.nem12"):
        net = net_from_nmi(blocks, "X")
    assert "kVAh_import" in net.columns
    assert "kVArh_import" in net.columns
    assert net["kVAh_import"].iloc[0] == pytest.approx(7.5)   # measured T, not derived 5.0
    assert net["kVArh_import"].iloc[0] == pytest.approx(4.0)
    # T must not falsely warn as "site load that should be summed".
    assert not any("site load" in r.message for r in caplog.records)
    assert not any("not being summed" in r.message.lower() for r in caplog.records)


def test_net_load_kVAh_derived_when_T_absent():
    """When no T-channel exists, kVAh_import = sqrt(E² + Q²) per interval."""
    idx = pd.date_range("2024-01-01", periods=4, freq="30min")
    e1 = pd.DataFrame({"kWh": [3.0] * 4}, index=idx)
    q1 = pd.DataFrame({"kWh": [4.0] * 4}, index=idx)
    blocks = {("X", "E1"): e1, ("X", "Q1"): q1}
    net = net_from_nmi(blocks, "X")
    assert net["kVAh_import"].iloc[0] == pytest.approx(5.0)


def test_net_load_K_channel_paired_with_B_export():
    """K* is reactive export — surfaced as kVArh_export; kVAh_export from B+K."""
    idx = pd.date_range("2024-01-01", periods=4, freq="30min")
    e1 = pd.DataFrame({"kWh": [1.0] * 4}, index=idx)
    b1 = pd.DataFrame({"kWh": [3.0] * 4}, index=idx)
    k1 = pd.DataFrame({"kWh": [4.0] * 4}, index=idx)
    blocks = {("X", "E1"): e1, ("X", "B1"): b1, ("X", "K1"): k1}
    net = net_from_nmi(blocks, "X")
    assert net["kVArh_export"].iloc[0] == pytest.approx(4.0)
    assert net["kVAh_export"].iloc[0] == pytest.approx(5.0)   # sqrt(3² + 4²)


def test_net_load_unknown_suffix_still_warns(caplog):
    """Genuinely unrecognised suffixes (e.g. Z*) should still warn."""
    import logging
    idx = pd.date_range("2024-01-01", periods=48, freq="30min")
    e1 = pd.DataFrame({"kWh": [1.0] * 48}, index=idx)
    z9 = pd.DataFrame({"kWh": [20.0] * 48}, index=idx)   # 960 kWh / 0.96 MWh — above 0.5 MWh threshold
    blocks = {("X", "E1"): e1, ("X", "Z9"): z9}
    with caplog.at_level(logging.WARNING, logger="wem_solar_bess_optimiser.io.nem12"):
        net_from_nmi(blocks, "X")
    assert any("unrecognised suffix" in r.message for r in caplog.records)
