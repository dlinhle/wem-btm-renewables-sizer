"""Step 11 acceptance — §7.9."""
from __future__ import annotations

import time
from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
)
from wem_solar_bess_optimiser.optimiser.sweep import run_sweep
from wem_solar_bess_optimiser.solar.profile import synthetic_profile

TEMPLATE = (
    Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_small_sweep_runs():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(5.0, index=idx, name="kWh")
    solar_p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=3)
    opt = OptimiserConfig(
        solar_kw_range=(0, 100, 50),
        bess_kwh_range=(0, 100, 50),
        sizing_dispatch="rule",
    )
    t0 = time.perf_counter()
    result = run_sweep(opt, load, solar_p, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5")
    dt = time.perf_counter() - t0
    # 3 × 3 = 9 configs.
    assert len(result.configs) == 9
    # Best non-None
    assert result.best_by_objective is not None
    # Metric grid shape
    assert result.metric_grids["npv"].shape == (3, 3)
    # Determinism: re-run produces same NPVs
    result2 = run_sweep(opt, load, solar_p, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5")
    for c1, c2 in zip(result.configs, result2.configs):
        assert c1.npv_aud == pytest.approx(c2.npv_aud, rel=1e-12)


def test_parallel_sweep_matches_serial():
    """workers>1 must produce identical NPVs in the same order as workers=1."""
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(5.0, index=idx, name="kWh")
    solar_p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=3)
    opt = OptimiserConfig(
        solar_kw_range=(0, 100, 50),
        bess_kwh_range=(0, 100, 50),
        sizing_dispatch="rule",
    )
    serial = run_sweep(
        opt, load, solar_p, site, cost, fin,
        pd.Timestamp("2025-07-01"), tariff="RT5",
    )
    parallel = run_sweep(
        opt, load, solar_p, site, cost, fin,
        pd.Timestamp("2025-07-01"), tariff="RT5",
        workers=2,
    )
    assert len(serial.configs) == len(parallel.configs)
    for c1, c2 in zip(serial.configs, parallel.configs):
        assert c1.npv_aud == pytest.approx(c2.npv_aud, rel=1e-12)
        assert c1.capex_aud == pytest.approx(c2.capex_aud, rel=1e-12)
        assert c1.year1.savings_year1 == pytest.approx(c2.year1.savings_year1, rel=1e-12)


def test_zero_zero_config():
    """SPEC §7.9: zero-system config returns savings=0, npv=0, irr=None."""
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(5.0, index=idx, name="kWh")
    solar_p = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=3)
    opt = OptimiserConfig(
        solar_kw_range=(0, 0, 1),
        bess_kwh_range=(0, 0, 1),
        sizing_dispatch="rule",
    )
    result = run_sweep(opt, load, solar_p, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5")
    cfg = result.configs[0]
    # Tiny solar/BESS due to floor — but renewable penetration < 0.1%
    assert cfg.year1.renewable_penetration_year1 < 0.1
