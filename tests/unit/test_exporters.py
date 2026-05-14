"""Step 15 acceptance — §9.4."""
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
    Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_export_bundle_round_trip(tmp_path):
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(5.0, index=idx, name="kWh")
    sp = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=2)
    opt = OptimiserConfig(
        solar_kw_range=(0, 50, 50),
        bess_kwh_range=(0, 50, 50),
        sizing_dispatch="rule",
    )
    sweep = run_sweep(opt, load, sp, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5")
    cmap = build_calendar_map(idx, pd.Timestamp("2025-07-01"), pd.Timestamp("2026-07-01"))
    paths = export_bundle(tmp_path, sweep, pd.Timestamp("2025-07-01"), calendar_map=cmap)
    assert paths["csv"].exists()
    assert paths["html"].exists()
    assert "calendar_map" in paths and paths["calendar_map"].exists()
    # HTML contains the active FY string
    html = paths["html"].read_text(encoding="utf-8")
    assert "2025-26" in html
    # CSV has the expected columns
    df = pd.read_csv(paths["csv"])
    assert "npv_aud" in df.columns
    assert "renewable_pct_year1" in df.columns
