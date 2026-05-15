"""No-system baseline (s0_b0) row sanity — must report a clean nothing-happened.

Tests target the `_make_no_system_config` helper directly with a synthetic
load profile, avoiding the full sweep pipeline (which would need a 12-month
fixture). The pre-existing 7-day fixture in tests/fixtures is too short for
load_profile's coverage check.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import FinanceConfig, SiteStandingData
from wem_solar_bess_optimiser.optimiser.sweep import _make_no_system_config


_TEMPLATE_YAML = (
    Path(__file__).parent.parent.parent
    / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


@pytest.fixture(scope="module")
def synthetic_load() -> pd.Series:
    """One year of 30-min flat-ish load — enough for cost_stack to resolve."""
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    # 50 kWh per 30-min = 100 kW flat. Annual = 50 × 48 × 365 = 876 MWh.
    return pd.Series(50.0, index=idx, name="kWh")


@pytest.fixture(scope="module")
def baseline_cfg(synthetic_load):
    """A no-system ConfigFullResult built directly via _make_no_system_config."""
    cost_inputs = load_cost_stack(_TEMPLATE_YAML)
    site = SiteStandingData(tni="WMUR", voltage="LV", assumed_power_factor=0.9)
    fin = FinanceConfig(project_life_years=10)
    return _make_no_system_config(
        load=synthetic_load, site=site, cost_inputs=cost_inputs,
        finance=fin, tariff="RT34", coupling="AC",
    )


def test_no_system_baseline_capex_zero(baseline_cfg):
    assert baseline_cfg.year1.solar.dc_kw == 0.0
    assert baseline_cfg.year1.bess.energy_kwh == 0.0
    assert baseline_cfg.capex_aud == 0.0
    assert baseline_cfg.capex_breakdown["year0_total"] == 0.0


def test_no_system_baseline_financials_zero_or_none(baseline_cfg):
    """capex=0 → NPV=0 by construction; IRR and payback are mathematically
    undefined and must surface as None (rendered as "—" in the HTML)."""
    assert baseline_cfg.npv_aud == 0.0
    assert baseline_cfg.irr is None
    assert baseline_cfg.payback_years is None


def test_no_system_baseline_savings_exactly_zero(baseline_cfg):
    """Critical: with no system, savings must be EXACTLY 0 — not -$802 from
    asymmetric export accounting between the baseline and with-system
    compute_cost_stack calls."""
    assert baseline_cfg.year1.savings_year1 == 0.0
    assert baseline_cfg.year1.baseline_cost_year1 == baseline_cfg.year1.with_system_cost_year1
    # Year-by-year savings stream must be all zero.
    assert all(s == 0.0 for s in baseline_cfg.savings_by_year)
    # And the cashflow stream (length n_years + 1).
    assert all(cf == 0.0 for cf in baseline_cfg.cashflows)


def test_no_system_baseline_no_phantom_export_or_generation(baseline_cfg):
    """Without a system, there is no generation, no export, and the BESS
    series are all zero — even on NMIs whose source data has B-channel
    exports baked in (the fix here only removes the phantom-system
    artefact; passthrough of pre-existing site exports is a separate
    concern not addressed in this helper)."""
    y1 = baseline_cfg.year1
    assert y1.annual_solar_generation_kwh == 0.0
    assert y1.annual_solar_export_kwh == 0.0
    assert y1.annual_bess_throughput_kwh == 0.0
    assert float(y1.bess_charge_kwh.sum()) == 0.0
    assert float(y1.bess_discharge_kwh.sum()) == 0.0
    assert float(y1.solar_ac_kwh.sum()) == 0.0
    assert float(y1.grid_export_kwh.sum()) == 0.0


def test_no_system_baseline_annual_kpis_consistent(baseline_cfg):
    """Every year's AnnualKPI must have baseline_cost == with_system_cost
    (so savings = 0 across the whole project life)."""
    for kpi in baseline_cfg.annual_kpi_by_year:
        assert kpi.savings_aud == 0.0
        assert kpi.baseline_cost_aud == kpi.with_system_cost_aud
        assert kpi.grid_export_kwh == 0.0
        assert kpi.solar_generation_kwh == 0.0


def test_no_system_baseline_excluded_from_stage2(baseline_cfg):
    """Stage-2 developer overlay should never run on the no-system baseline
    — there's nothing to develop."""
    assert baseline_cfg.developer is None
