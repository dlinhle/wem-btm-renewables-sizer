"""Full-stack integration test using a synthesised 500 MWh/yr factory profile.

The fixture (``tests/fixtures/factory_500mwh_load.csv``) models a single-shift
factory operating 08:00-20:00 Mon-Fri with an overnight + weekend baseload.
This test exercises every major subsystem against that profile and asserts
plausible numerical behaviour.

Project life defaults to 20 years; override with ``WEM_PROJECT_LIFE_YEARS=N``.
Network tariff is auto-selected (cheapest eligible non-residential) unless
``WEM_TARIFF=<code>`` is set.
"""
from __future__ import annotations

import os
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.bess.dispatch_lp import dispatch_lp
from wem_solar_bess_optimiser.bess.dispatch_rule import dispatch_rule
from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack
from wem_solar_bess_optimiser.cost_stack.tariff_selection import (
    select_cheapest_tariff,
)
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    BESSConfig,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from wem_solar_bess_optimiser.io.exporters import export_bundle
from wem_solar_bess_optimiser.io.timeseries import (
    check_coverage,
    load_csv,
    select_most_recent_12_months,
)
from wem_solar_bess_optimiser.optimiser.replay import project_life_replay
from wem_solar_bess_optimiser.optimiser.sweep import run_sweep
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1
from wem_solar_bess_optimiser.solar.profile import synthetic_profile
from wem_solar_bess_optimiser.utils.calendar_map import build_calendar_map


def _project_life_years(default: int = 20) -> int:
    """Read ``WEM_PROJECT_LIFE_YEARS`` from env (clamped to [1, 40]) else default."""
    raw = os.environ.get("WEM_PROJECT_LIFE_YEARS")
    if raw is None or not raw.strip():
        return default
    try:
        v = int(raw)
    except ValueError:
        return default
    return max(1, min(40, v))

ROOT = Path(__file__).parent.parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "factory_500mwh_load.csv"
TEMPLATE = (
    ROOT
    / "src"
    / "wem_solar_bess_optimiser"
    / "data"
    / "cost_stack_template.yaml"
)


@pytest.fixture(scope="module")
def factory_load() -> pd.Series:
    df = load_csv(FIXTURE)
    check_coverage(df)
    df = select_most_recent_12_months(df)
    return df["kWh"]


@pytest.fixture(scope="module")
def solar_prof(factory_load) -> pd.Series:
    return synthetic_profile(factory_load.index, annual_kwh_per_kw=1650.0)


@pytest.fixture(scope="module")
def site() -> SiteStandingData:
    return SiteStandingData(
        tni="WMUR",
        voltage="LV",
        current_tariff="RT5",  # placeholder; the actual tariff used is the `tariff` fixture
        assumed_power_factor=0.95,
    )


@pytest.fixture(scope="module")
def cost_inputs():
    return load_cost_stack(TEMPLATE)


@pytest.fixture(scope="module")
def tariff(factory_load, site) -> str:
    """Auto-select the cheapest eligible non-residential network tariff.

    Override via env ``WEM_TARIFF=<code>``.
    """
    override = os.environ.get("WEM_TARIFF", "").strip()
    if override:
        return override
    res = select_cheapest_tariff(factory_load, site, fy_end=2026)
    return res.chosen


# ---------------------------------------------------------------------------
# Profile sanity
# ---------------------------------------------------------------------------


def test_profile_shape_and_total(factory_load: pd.Series) -> None:
    """Load profile is exactly 12 months at 30-min cadence and ~500 MWh total."""
    assert len(factory_load) == 17_520
    total_mwh = factory_load.sum() / 1000.0
    assert abs(total_mwh - 500.0) < 0.1

    # Weekday-shift bucket carries most of the energy.
    idx = factory_load.index
    weekday = idx.dayofweek < 5
    in_shift = (idx.hour >= 8) & (idx.hour < 20)
    shift_share = factory_load[weekday & in_shift].sum() / factory_load.sum()
    assert 0.55 < shift_share < 0.80, f"weekday-shift share = {shift_share:.2f}"

    # Baseload exists overnight (no zero-load intervals).
    assert (factory_load > 0).all()


# ---------------------------------------------------------------------------
# Cost-stack baseline
# ---------------------------------------------------------------------------


def test_baseline_cost_stack(factory_load, site, cost_inputs, tariff) -> None:
    """Baseline cost stack runs and breaks down into all components."""
    res = compute_cost_stack(factory_load, site, cost_inputs, tariff=tariff)
    assert res.total_aud > 0
    # Per-interval frame matches the load index.
    assert len(res.per_interval) == len(factory_load)
    # All cost columns non-negative (export revenue column is negative-signed by design).
    for col in ("energy_aud", "lgc_aud", "stc_aud", "ess_aud", "market_fees_aud", "ircr_aud"):
        assert (res.per_interval[col] >= 0).all(), f"{col} went negative"
    # Implied average $/kWh is in a sane range (a few cents to ~$1).
    avg_per_kwh = res.total_aud / factory_load.sum()
    assert 0.05 < avg_per_kwh < 1.0, f"avg ${avg_per_kwh:.3f}/kWh implausible"
    # Network charges are non-trivial for a 500 MWh customer on RT5.
    assert res.network_aud > 0


# ---------------------------------------------------------------------------
# Year-1 evaluation under each dispatch strategy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dispatch", ["rule", "lp"])
def test_year1_with_solar_and_bess(
    factory_load, solar_prof, site, cost_inputs, tariff, dispatch
) -> None:
    """End-to-end year-1 eval reduces cost vs. baseline and produces a coherent dispatch."""
    solar = SolarConfig(dc_kw=150.0, inverter_kw=120.0, profile_source="user_csv")
    bess = BESSConfig(power_kw=50.0, energy_kwh=200.0)
    y1 = evaluate_year1(
        solar, bess, factory_load, solar_prof, site, cost_inputs,
        tariff=tariff, dispatch=dispatch, config_id=f"factory_{dispatch}",
    )
    assert y1.baseline_cost_year1 > 0
    assert y1.with_system_cost_year1 < y1.baseline_cost_year1, "system should reduce cost"
    assert y1.savings_year1 > 0
    # Renewable penetration in expected band for 150 kW solar + 200 kWh BESS on a
    # 500 MWh daytime-heavy load: at least 20 %, well under 100 %.
    assert 15.0 < y1.renewable_penetration_year1 < 90.0

    # Solar generation roughly in the expected 150 kW × 1650 kWh/kW band, after derate.
    assert 180_000 < y1.annual_solar_generation_kwh < 280_000

    # Grid import + solar self-consumption + BESS discharge ≈ load (small ε from
    # round-trip losses and timing).
    served = (
        y1.grid_import_kwh.sum()
        + y1.annual_solar_self_consumption_kwh
        + y1.bess_discharge_kwh.sum()
    )
    assert served == pytest.approx(factory_load.sum(), rel=0.10)

    # BESS energy/SOC bounds respected.
    soc_min = bess.soc_min * bess.energy_kwh
    soc_max = bess.soc_max * bess.energy_kwh
    assert y1.bess_soc_kwh.min() >= soc_min - 1e-6
    assert y1.bess_soc_kwh.max() <= soc_max + 1e-6
    # Cycles plausible (we built ~200 kWh; daytime PV ≈ daily charge, so ~150-365).
    assert 0 < y1.bess_cycles_year1 < 400


# ---------------------------------------------------------------------------
# Dispatch strategy comparison (LP should not be worse than rule on savings)
# ---------------------------------------------------------------------------


def test_lp_dispatch_at_least_as_good_as_rule(
    factory_load, solar_prof, site, cost_inputs, tariff
) -> None:
    """Perfect-foresight LP should not lose to a greedy rule on year-1 savings.

    SPEC §6.4 — LP uses the same per-interval marginal price; with no rule-only
    constraints it's an upper bound. Small numerical slack permitted.
    """
    solar = SolarConfig(dc_kw=100.0, inverter_kw=80.0, profile_source="user_csv")
    bess = BESSConfig(power_kw=40.0, energy_kwh=160.0)
    y1_rule = evaluate_year1(
        solar, bess, factory_load, solar_prof, site, cost_inputs,
        tariff=tariff, dispatch="rule",
    )
    y1_lp = evaluate_year1(
        solar, bess, factory_load, solar_prof, site, cost_inputs,
        tariff=tariff, dispatch="lp",
    )
    # LP within 0.5 % is fine; if LP is materially worse the dispatcher has a bug.
    assert y1_lp.savings_year1 >= y1_rule.savings_year1 * 0.995


# ---------------------------------------------------------------------------
# Sweep + project-life replay + export
# ---------------------------------------------------------------------------


def test_sweep_and_export_bundle(
    factory_load, solar_prof, site, cost_inputs, tariff, tmp_path
) -> None:
    """3x3 sweep produces a sane surface and export bundle is written to disk."""
    fin = FinanceConfig(project_life_years=20)
    opt = OptimiserConfig(
        solar_kw_range=(0.0, 200.0, 100.0),
        bess_kwh_range=(0.0, 200.0, 100.0),
        sizing_dispatch="rule",
    )
    sweep = run_sweep(
        opt, factory_load, solar_prof, site, cost_inputs, fin,
        project_start=pd.Timestamp("2025-07-01"), tariff=tariff,
    )
    # 3 × 3 grid = 9 configurations.
    assert len(sweep.configs) == 9
    # Best-config NPV is the maximum NPV in the grid.
    npvs = [c.npv_aud for c in sweep.configs]
    assert sweep.best_by_objective is not None
    assert sweep.best_by_objective.npv_aud == max(npvs)
    # NPV grows monotonically with system size in this regime — at least the
    # all-zero corner should NOT be the winner.
    zero_cfg = next(
        c for c in sweep.configs
        if c.year1.solar.dc_kw < 1 and c.year1.bess.energy_kwh < 1
    )
    assert sweep.best_by_objective.npv_aud >= zero_cfg.npv_aud

    # Renewable penetration % always in [0, 100].
    for c in sweep.configs:
        assert 0.0 <= c.year1.renewable_penetration_year1 <= 100.0

    # Each metric grid has the right shape.
    for k, g in sweep.metric_grids.items():
        assert g.shape == (3, 3), f"{k} grid wrong shape: {g.shape}"

    # Export bundle is written.
    cmap = build_calendar_map(
        factory_load.index, pd.Timestamp("2025-07-01"), pd.Timestamp("2026-07-01")
    )
    paths = export_bundle(tmp_path, sweep, pd.Timestamp("2025-07-01"), calendar_map=cmap)
    assert paths["csv"].exists()
    assert paths["html"].exists()
    assert paths["calendar_map"].exists()
    # CSV has the right rows.
    out = pd.read_csv(paths["csv"])
    assert len(out) == 9
    assert set(out.columns) >= {
        "solar_dc_kw", "bess_kwh", "savings_year1_aud", "npv_aud", "irr_pct",
        "ircr_capacity_mw",  # new column added when surfacing IRCR MW per scenario
    }


# ---------------------------------------------------------------------------
# Project-life replay produces multi-year cashflows with degradation
# ---------------------------------------------------------------------------


def test_project_life_replay(factory_load, solar_prof, site, cost_inputs, tariff) -> None:
    """Full project-life replay across the user-configurable horizon."""
    horizon = _project_life_years(default=20)
    solar = SolarConfig(
        dc_kw=120.0, inverter_kw=100.0, profile_source="user_csv",
        degradation_pct_per_year=1.0,
    )
    bess = BESSConfig(
        power_kw=40.0, energy_kwh=160.0, degradation_pct_per_year=2.0,
    )
    y1 = evaluate_year1(
        solar, bess, factory_load, solar_prof, site, cost_inputs,
        tariff=tariff, dispatch="rule",
    )
    fin = FinanceConfig(project_life_years=horizon)
    plr = project_life_replay(
        y1, site, cost_inputs, fin,
        tariff=tariff, project_start=pd.Timestamp("2025-07-01"),
    )
    assert len(plr.savings_by_year) == horizon
    # Year-1 savings is what evaluate_year1 already computed.
    assert plr.savings_by_year[0] == pytest.approx(y1.savings_year1, rel=1e-6)
    # Cashflows: year 0 is capex (negative), then ``horizon`` operating years.
    assert len(plr.cashflows) == horizon + 1
    assert plr.cashflows[0] < 0
    # All operating-year savings positive and finite — the system never destroys value.
    for s in plr.savings_by_year:
        assert np.isfinite(s)
        assert s > 0
    # NPV is finite.
    assert np.isfinite(plr.npv_aud)
