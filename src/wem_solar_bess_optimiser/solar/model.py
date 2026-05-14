"""Solar system model: DC→AC, clipping, derate, degradation. SPEC §4.2."""
from __future__ import annotations

import pandas as pd

from ..domain.types import SolarConfig

INVERTER_EFF = 0.98


def year_ac_output(
    profile_kwh_per_kw: pd.Series,
    config: SolarConfig,
    year_index: int = 0,
) -> pd.Series:
    """Return year-N AC kWh per interval.

    profile_kwh_per_kw: normalised generation (kWh/kW DC per 30-min) aligned to project year 1.
    year_index: 0-based project year (year 0 == year 1).
    """
    # 1) Scale to DC nameplate
    dc = profile_kwh_per_kw * config.dc_kw
    # 2) Derate (soiling etc.)
    dc = dc * config.soiling_and_other_derate
    # 3) Degradation
    if year_index > 0:
        dc = dc * (1.0 - config.degradation_pct_per_year / 100.0) ** year_index
    # 4) Inverter clipping (AC-coupled). 30-min interval = 0.5 h → max AC kWh = inverter_kw * 0.5
    interval_hours = 0.5
    max_ac_kwh = config.inverter_kw * interval_hours
    ac = (dc * INVERTER_EFF).clip(upper=max_ac_kwh)
    return ac.rename("solar_ac_kwh")


def annual_clipping_pct(profile_kwh_per_kw: pd.Series, config: SolarConfig) -> float:
    """Estimate annual energy lost to clipping (year 1)."""
    dc = profile_kwh_per_kw * config.dc_kw * config.soiling_and_other_derate
    ac = year_ac_output(profile_kwh_per_kw, config, 0)
    return float(1.0 - (ac.sum() / max(dc.sum() * INVERTER_EFF, 1e-9))) * 100.0
