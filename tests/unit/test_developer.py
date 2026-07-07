"""Stage-2 developer financial overlay — PPA pricing sensitivity."""
from __future__ import annotations

from types import SimpleNamespace

import pandas as pd
import pytest

from wem_solar_bess_optimiser.domain.types import CYRateSeries, DeveloperConfig, FinanceConfig
from wem_solar_bess_optimiser.optimiser.developer import (
    DeveloperAnalysis,
    _amortising_debt_schedule,
    _replacement_schedule,
    _sinking_fund_schedule,
    _ppa_max_for_customer_savings,
    compute_developer_analysis,
)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _make_dev_cfg(**overrides) -> DeveloperConfig:
    defaults = dict(
        enabled=True,
        dev_fee_pct_of_capex=5.0,
        amc_pct_of_capex_per_year=2.0,
        battery_life_years=10,
        salvage_value_pct=0.0,
        ltc_pct=50.0,
        debt_rate_pct=8.0,
        debt_tenor_years=10,
        min_equity_irr_pct=11.0,
        ppa_escalation_pct=2.5,
        ppa_sensitivity_points=4,
        bess_replacement_cost_per_kwh_cy=CYRateSeries(
            unit="$/kWh",
            escalation_rate_pct=1.5,
            by_cy={2025: 450.0, 2030: 380.0, 2035: 320.0, 2040: 290.0},
        ),
    )
    defaults.update(overrides)
    return DeveloperConfig(**defaults)


def _make_finance(project_life_years: int = 25) -> FinanceConfig:
    return FinanceConfig(project_life_years=project_life_years)


def _make_synth_cfg(
    *,
    capex: float = 500_000.0,
    bess_kwh: float = 200.0,
    year1_savings: float = 90_000.0,
    baseline_y1: float = 200_000.0,
    with_system_y1: float = 110_000.0,
    renewable_y1: float = 600_000.0,    # kWh/yr supplied by solar+BESS to load
    n_years: int = 25,
    npv_aud: float = 100_000.0,
    solar_kwp: float = 0.0,             # 0 -> no solar fields (zero rooftop rent)
    solar_generation_kwh: float = 0.0,
    solar_self_consumption_kwh: float = 0.0,
):
    """Construct a minimal stand-in for ConfigFullResult that the stage-2
    module reads from. Only the fields it touches are populated."""
    bess = SimpleNamespace(energy_kwh=bess_kwh)
    year1 = SimpleNamespace(
        bess=bess,
        solar=SimpleNamespace(dc_kw=solar_kwp),
        savings_year1=year1_savings,
        baseline_cost_year1=baseline_y1,
        with_system_cost_year1=with_system_y1,
        renewable_product_cost_year1=1_200.0,
        annual_solar_generation_kwh=solar_generation_kwh,
        annual_solar_self_consumption_kwh=solar_self_consumption_kwh,
    )
    annual_kpi_by_year = [
        SimpleNamespace(renewable_supplied_kwh=renewable_y1 * (0.995 ** y))
        for y in range(n_years)
    ]
    opex_by_year = [5_000.0 * (1.025 ** y) for y in range(n_years)]
    return SimpleNamespace(
        capex_aud=capex,
        npv_aud=npv_aud,
        year1=year1,
        annual_kpi_by_year=annual_kpi_by_year,
        opex_by_year=opex_by_year,
        developer=None,
    )


# ---------------------------------------------------------------------------
# Debt schedule
# ---------------------------------------------------------------------------


def test_amortising_debt_matches_hand_calc():
    sched = _amortising_debt_schedule(1_000_000.0, 8.0, 10, 25)
    # Sum of principal repayments equals principal.
    assert sum(sched.principal_repaid_by_year) == pytest.approx(1_000_000.0, abs=1e-2)
    # Level payment over the tenor; zero thereafter.
    for y in range(10):
        assert sched.payment_by_year[y] > 0
    for y in range(10, 25):
        assert sched.payment_by_year[y] == 0.0
    # First-year payment: PMT(8%, 10, -1_000_000) ≈ 149_029.49
    assert sched.payment_by_year[0] == pytest.approx(149_029.49, abs=1.0)
    # Balance is zero at end of tenor.
    assert sched.closing_balance_by_year[9] == pytest.approx(0.0, abs=1.0)


def test_amortising_debt_zero_principal():
    sched = _amortising_debt_schedule(0.0, 8.0, 10, 25)
    assert all(p == 0.0 for p in sched.payment_by_year)


# ---------------------------------------------------------------------------
# Sinking fund
# ---------------------------------------------------------------------------


def test_sinking_fund_even_spread_single_replacement():
    # Replacement at year 10 of $200k, battery life 10y → spread evenly
    # over years 1..10 = $20k/year. Balance is fully drawn at year 10.
    contrib, balance, shortfall = _sinking_fund_schedule(
        {10: 200_000.0}, n_years=25, accrual_window_years=10,
    )
    for y_idx in range(10):
        assert contrib[y_idx] == pytest.approx(20_000.0)
    # Years 11..25 receive no contribution.
    assert sum(contrib[10:]) == 0.0
    # Balance climbs $20k/year up to $200k at year 10, then drops to 0.
    assert balance[8] == pytest.approx(180_000.0)
    assert balance[9] == pytest.approx(0.0, abs=1e-6)
    # No shortfall — even spread doesn't track shortfalls.
    assert shortfall == {}


def test_sinking_fund_short_window_truncates_evenly():
    # Replacement at year 2 with 10y battery life — window truncates to
    # 2 years (years 1 and 2). $100k / 2 = $50k each year. No shortfall
    # in the new algorithm — the contribution itself just spikes.
    contrib, balance, shortfall = _sinking_fund_schedule(
        {2: 100_000.0}, n_years=5, accrual_window_years=10,
    )
    assert contrib[0] == pytest.approx(50_000.0)
    assert contrib[1] == pytest.approx(50_000.0)
    assert shortfall == {}


def test_sinking_fund_two_replacements_non_overlapping_windows():
    # 25y project, 10y batteries → replacements at years 10 and 20.
    # Each accrual window = 10y. R=10 spreads over years 1..10 = $10k/yr;
    # R=20 spreads over years 11..20 = $10k/yr. The two windows abut but
    # don't overlap.
    contrib, balance, shortfall = _sinking_fund_schedule(
        {10: 100_000.0, 20: 100_000.0},
        n_years=25,
        accrual_window_years=10,
    )
    for y_idx in range(10):
        assert contrib[y_idx] == pytest.approx(10_000.0)
    for y_idx in range(10, 20):
        assert contrib[y_idx] == pytest.approx(10_000.0)
    assert sum(contrib[20:]) == 0.0
    # Balance: $10k/year up to $100k at year 10 → 0 → $10k/year up to
    # $100k at year 20 → 0.
    assert balance[9] == pytest.approx(0.0, abs=1e-6)
    assert balance[19] == pytest.approx(0.0, abs=1e-6)
    assert balance[14] == pytest.approx(50_000.0)
    assert shortfall == {}


# ---------------------------------------------------------------------------
# Replacement schedule
# ---------------------------------------------------------------------------


def test_replacement_years_25y_life_10y_battery():
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    repls = _replacement_schedule(
        bess_kwh=200.0,
        project_start=pd.Timestamp("2026-07-01"),
        dev=dev,
        finance=fin,
    )
    # Replacements at year 10 and year 20.
    assert sorted(repls) == [10, 20]
    # Cost positive in both years.
    assert all(v > 0 for v in repls.values())


def test_no_replacements_when_project_shorter_than_battery_life():
    dev = _make_dev_cfg(battery_life_years=15)
    fin = _make_finance(project_life_years=10)
    repls = _replacement_schedule(200.0, pd.Timestamp("2026-07-01"), dev, fin)
    assert repls == {}


def test_no_replacements_when_no_bess():
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    repls = _replacement_schedule(0.0001, pd.Timestamp("2026-07-01"), dev, fin)
    assert repls == {}


# ---------------------------------------------------------------------------
# PPA max — closed form
# ---------------------------------------------------------------------------


def test_ppa_max_gives_zero_customer_savings():
    # Year-1 savings $90k, renewable supplied 600 MWh → ppa_max = 90000/600000 = $0.15/kWh.
    ppa_max = _ppa_max_for_customer_savings(90_000.0, 600_000.0)
    assert ppa_max == pytest.approx(0.15)


def test_ppa_max_none_when_no_savings():
    assert _ppa_max_for_customer_savings(-100.0, 600_000.0) is None
    assert _ppa_max_for_customer_savings(0.0, 600_000.0) is None
    assert _ppa_max_for_customer_savings(90_000.0, 0.0) is None


# ---------------------------------------------------------------------------
# Orchestrator — happy path + infeasibility
# ---------------------------------------------------------------------------


def test_compute_developer_analysis_happy_path():
    cfg = _make_synth_cfg()
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    assert isinstance(res, DeveloperAnalysis)
    assert res.feasible
    assert res.ppa_min_per_kwh is not None
    assert res.ppa_max_per_kwh is not None
    assert res.ppa_min_per_kwh <= res.ppa_max_per_kwh
    # Sensitivity grid: exact bracket bounds at the ends, interior on the
    # $0.0025/kWh lattice, no gap exceeding the step, at least the floor of 4.
    prices = [p.ppa_price_per_kwh for p in res.price_points]
    assert len(prices) >= 4
    step = dev.ppa_sensitivity_max_step_per_kwh
    assert prices[0] == pytest.approx(res.ppa_min_per_kwh, abs=1e-12)   # exact min
    assert prices[-1] == pytest.approx(res.ppa_max_per_kwh, abs=1e-12)  # exact max
    for p in prices[1:-1]:
        assert p / step == pytest.approx(round(p / step), abs=1e-6)     # interior on lattice
    diffs = [b - a for a, b in zip(prices, prices[1:])]
    assert min(diffs) > 0                        # strictly increasing
    assert max(diffs) <= step + 1e-9             # no gap exceeds the step
    # Ppa_max row (exact) gives ~0 year-1 customer savings.
    last = res.price_points[-1]
    assert last.year1_customer_savings_aud == pytest.approx(0.0, abs=1.0)
    # Ppa_min row (exact) gives equity IRR at (or just above) the floor.
    first = res.price_points[0]
    assert first.equity_irr_pct is not None
    assert first.equity_irr_pct >= dev.min_equity_irr_pct - 0.5
    # Replacement years are surfaced.
    assert res.replacement_years == [10, 20]
    # Debt schedule is built once and shared (PPA-invariant).
    assert res.debt_schedule is not None
    assert res.debt_schedule.tenor_years == 10


def test_compute_developer_analysis_irr_increases_with_ppa():
    """Equity IRR must be monotone non-decreasing as PPA price rises."""
    cfg = _make_synth_cfg()
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    irrs = [
        p.equity_irr_pct for p in res.price_points
        if p.equity_irr_pct is not None
    ]
    assert irrs == sorted(irrs)


def test_compute_developer_analysis_infeasible_when_min_above_max():
    """A high IRR floor + thin year-1 savings should make the bracket empty."""
    cfg = _make_synth_cfg(year1_savings=5_000.0)   # very thin savings → tiny ppa_max
    dev = _make_dev_cfg(min_equity_irr_pct=25.0)   # very high IRR floor → big ppa_min
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    assert not res.feasible
    assert res.price_points == []
    assert res.notes  # explains why


def test_rooftop_rent_raises_ppa_floor_and_reports_detail():
    """Rooftop rental is a real developer opex, so the equity-IRR-floor PPA
    with rent must exceed the floor without it, and the rent detail must be
    surfaced (rate from the sliding scale on year-1 solar absorption)."""
    # 150 kWp array, 144 MWh generated, 108 MWh self-consumed -> 75% absorption
    # -> $52.4/kWp/yr on the default scale -> ~$7,860/yr year-1 rent (small
    # enough that the bracket stays feasible against the synth cfg's savings).
    cfg = _make_synth_cfg(
        solar_kwp=150.0,
        solar_generation_kwh=144_000.0,
        solar_self_consumption_kwh=108_000.0,
    )
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    assert res.feasible
    assert res.rooftop_absorption_pct == pytest.approx(75.0, abs=1e-6)
    assert res.rooftop_rent_rate_per_kwp == pytest.approx(52.4, abs=1e-6)
    assert res.rooftop_rent_year1_aud == pytest.approx(52.4 * 150.0, abs=1.0)
    # With rent the developer needs more PPA revenue to clear the IRR floor.
    assert res.ppa_min_per_kwh_no_rent is not None
    assert res.ppa_min_per_kwh > res.ppa_min_per_kwh_no_rent
    # The rent flows into each price point's cashflow.
    assert res.price_points[0].rooftop_rent_by_year[0] == pytest.approx(
        52.4 * 150.0, abs=1.0
    )


def test_rooftop_rent_disabled_matches_no_rent_floor():
    """With the rental disabled, the primary floor equals the no-rent floor."""
    cfg = _make_synth_cfg(
        solar_kwp=500.0,
        solar_generation_kwh=480_000.0,
        solar_self_consumption_kwh=360_000.0,
    )
    dev = _make_dev_cfg(rooftop_rental_enabled=False)
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    assert res.rooftop_rent_year1_aud == 0.0
    assert res.ppa_min_per_kwh == pytest.approx(res.ppa_min_per_kwh_no_rent, abs=1e-9)


def test_lvr_pct_is_50_at_default_settings():
    cfg = _make_synth_cfg()
    dev = _make_dev_cfg()
    fin = _make_finance(project_life_years=25)
    res = compute_developer_analysis(cfg, pd.Timestamp("2026-07-01"), dev, fin)
    # debt = 0.5*capex; equity = 0.5*capex + dev_fee. LVR = debt / (debt+equity).
    # With dev_fee = 5% of capex, equity = 0.55*capex → LVR = 0.5/(0.5+0.55) ≈ 47.6%.
    first = res.price_points[0]
    assert first.lvr_pct == pytest.approx(100.0 * 0.5 / (0.5 + 0.55), abs=0.1)
