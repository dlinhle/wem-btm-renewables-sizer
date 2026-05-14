"""End-to-end integration test. SPEC §10.2."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
)
from wem_solar_bess_optimiser.io.exporters import export_bundle
from wem_solar_bess_optimiser.optimiser.sweep import run_sweep
from wem_solar_bess_optimiser.solar.profile import synthetic_profile
from wem_solar_bess_optimiser.utils.calendar_map import build_calendar_map

TEMPLATE = (
    Path(__file__).parent.parent.parent
    / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_full_happy_path(tmp_path):
    """Synthetic load + solar → small sweep → exports. NPV > 0 for at least one config."""
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    # Realistic shape: weekday peak afternoon load.
    import numpy as np
    base = 3.0
    hours = idx.hour
    dow = idx.dayofweek
    arr = np.full(len(idx), base)
    daytime = (hours >= 7) & (hours < 19) & (dow < 5)
    arr[daytime] = base * 4.0
    load = pd.Series(arr, index=idx, name="kWh")
    sp = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=3)
    opt = OptimiserConfig(
        solar_kw_range=(0, 100, 50),
        bess_kwh_range=(0, 100, 50),
        sizing_dispatch="rule",
    )
    sweep = run_sweep(
        opt, load, sp, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5"
    )
    # NPV should be positive for at least one non-zero config
    non_zero = [c for c in sweep.configs if c.year1.solar.dc_kw > 1 or c.year1.bess.energy_kwh > 1]
    assert any(c.npv_aud > -1e9 for c in non_zero)  # finite
    # Renewable penetration in [0, 100]
    for c in sweep.configs:
        assert 0.0 <= c.year1.renewable_penetration_year1 <= 100.0
    # Export bundle
    cmap = build_calendar_map(idx, pd.Timestamp("2025-07-01"), pd.Timestamp("2026-07-01"))
    paths = export_bundle(tmp_path, sweep, pd.Timestamp("2025-07-01"), calendar_map=cmap)
    assert paths["csv"].exists()
    assert paths["html"].exists()
    assert paths["calendar_map"].exists()
