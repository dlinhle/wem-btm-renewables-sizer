"""Step 7 acceptance — §4.3."""
from __future__ import annotations

import pandas as pd
import pytest

from wem_solar_bess_optimiser.domain.types import SolarConfig
from wem_solar_bess_optimiser.solar.model import annual_clipping_pct, year_ac_output
from wem_solar_bess_optimiser.solar.profile import synthetic_profile


def test_synthetic_profile_sums_to_target():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    assert p.sum() == pytest.approx(1650.0, rel=1e-6)
    # Profile is non-negative; zero at night.
    assert (p >= 0).all()
    assert p[idx.hour == 23].sum() == 0.0


def test_100kw_dc_100kw_ac_perth_year_in_range():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    cfg = SolarConfig(dc_kw=100, inverter_kw=100, profile_source="user_csv")
    ac = year_ac_output(p, cfg, year_index=0)
    annual = float(ac.sum())
    # 100 kW DC × 1650 × derate × inverter_eff ≈ 156 MWh
    assert 145_000 <= annual <= 185_000


def test_dc_ac_ratio_15_causes_clipping():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    # 1.5 ratio: 150 kW DC / 100 kW AC
    cfg = SolarConfig(dc_kw=150, inverter_kw=100, profile_source="user_csv")
    pct = annual_clipping_pct(p, cfg)
    assert 1.0 <= pct <= 6.0, f"clipping {pct}% outside expected 1-6% band"


def test_year_25_degradation():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    p = synthetic_profile(idx)
    cfg = SolarConfig(dc_kw=100, inverter_kw=100, profile_source="user_csv", degradation_pct_per_year=0.5)
    y1 = year_ac_output(p, cfg, year_index=0).sum()
    y25 = year_ac_output(p, cfg, year_index=24).sum()
    expected = y1 * (1 - 0.005) ** 24
    assert float(y25) == pytest.approx(float(expected), rel=1e-4)
