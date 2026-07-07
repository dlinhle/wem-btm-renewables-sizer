"""Stage-2 developer financial overlay (PPA pricing sensitivity).

Layered on top of any stage-1 ``ConfigFullResult`` with positive self-funded
NPV: the developer funds capex, charges a $/kWh PPA on renewable energy
supplied to the customer's load, takes a development fee plus an annual
asset-management fee, replaces the battery every ``battery_life_years`` from
a sinking fund accrued **evenly over the battery's life window** preceding
each replacement (so equity CF stays positive in more years), raises debt at
the configured loan-to-capex ratio and amortises constant P+I, and reports
investor-project and equity returns.

The orchestrator is :func:`compute_developer_analysis`. It returns a
:class:`DeveloperAnalysis` with the PPA-price-min / PPA-price-max bracket
and a list of :class:`PPAPricePoint` rows for the sensitivity table.

Naming note: ``stage2_*`` already exists in :class:`OptimiserConfig` for an
unrelated sizing-pipeline concept (LP refinement on top-N candidates from
the sweep). This module deliberately uses ``developer`` / ``ppa`` /
``DeveloperAnalysis`` naming to avoid collision.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import numpy_financial as npf
import pandas as pd

from ..domain.types import DeveloperConfig, FinanceConfig
from ..utils.intervals import cy_for, resolve_rate
from . import finance as _fin


# ---------------------------------------------------------------------------
# Result dataclasses
# ---------------------------------------------------------------------------


@dataclass
class PPAPricePoint:
    ppa_price_per_kwh: float
    # Returns
    equity_irr_pct: Optional[float]
    year1_equity_yield_pct: Optional[float]
    avg_life_equity_yield_pct: Optional[float]
    # Developer Project IRR (post-fees, pre-debt). Historically named
    # `investor_project_irr_pct`; field name retained for backwards
    # compatibility but rendered as "Developer Project IRR" in all reports.
    investor_project_irr_pct: Optional[float]
    # Customer view
    year1_customer_savings_aud: float
    pct_reduction_total_elec_cost: float
    year1_greenpower_aud: float
    # Management fees — surfaced for the modal's KPI tiles.
    dev_fee_aud: float = 0.0                # year-0, equity-funded
    dev_fee_pct_of_capex: float = 0.0
    amc_year1_aud: float = 0.0
    amc_pct_of_capex_per_year: float = 0.0
    # Capital structure
    debt_aud: float = 0.0
    equity_aud: float = 0.0
    lvr_pct: float = 0.0
    # Per-year detail for the second-level drill-down modal
    investor_project_cashflows: list[float] = field(default_factory=list)
    debt_service_cashflows: list[float] = field(default_factory=list)
    equity_cashflows: list[float] = field(default_factory=list)
    ppa_revenue_by_year: list[float] = field(default_factory=list)
    amc_by_year: list[float] = field(default_factory=list)
    rooftop_rent_by_year: list[float] = field(default_factory=list)
    sinking_fund_contribution_by_year: list[float] = field(default_factory=list)
    sinking_fund_balance_by_year: list[float] = field(default_factory=list)
    replacement_gross_capex_by_year: list[float] = field(default_factory=list)
    replacement_shortfall_by_year: list[float] = field(default_factory=list)


@dataclass
class DebtSchedule:
    """Constant P+I amortisation over ``tenor`` years; zero thereafter."""
    principal: float
    rate_pct: float
    tenor_years: int
    n_years: int
    payment_by_year: list[float] = field(default_factory=list)        # length n_years
    interest_by_year: list[float] = field(default_factory=list)
    principal_repaid_by_year: list[float] = field(default_factory=list)
    closing_balance_by_year: list[float] = field(default_factory=list)


@dataclass
class DeveloperAnalysis:
    feasible: bool
    ppa_min_per_kwh: Optional[float]
    ppa_max_per_kwh: Optional[float]
    # PPA floor (equity-IRR-target price) computed WITHOUT the rooftop rental,
    # for side-by-side comparison. ``ppa_min_per_kwh`` above is the primary
    # value and INCLUDES the rental cost when it is enabled.
    ppa_min_per_kwh_no_rent: Optional[float] = None
    # Rooftop rental disclosure (year-1 figures; escalates thereafter).
    rooftop_rent_year1_aud: float = 0.0
    rooftop_rent_rate_per_kwp: float = 0.0
    rooftop_absorption_pct: float = 0.0
    price_points: list[PPAPricePoint] = field(default_factory=list)
    debt_schedule: Optional[DebtSchedule] = None
    replacement_years: list[int] = field(default_factory=list)
    replacement_capex_by_replacement_year: dict[int, float] = field(default_factory=dict)
    notes: list[str] = field(default_factory=list)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _amortising_debt_schedule(
    principal: float, rate_pct: float, tenor_years: int, n_years: int
) -> DebtSchedule:
    """Constant annual P+I; zero payments after the tenor expires."""
    rate = rate_pct / 100.0
    payments: list[float] = []
    interests: list[float] = []
    principals_repaid: list[float] = []
    balances: list[float] = []
    balance = float(principal)
    if tenor_years <= 0 or rate < 0:
        raise ValueError("tenor_years must be > 0 and rate_pct >= 0")
    # numpy_financial.pmt returns a *negative* value for an outflow when
    # pv > 0 — sign-flip so payment_by_year reads positive (cash leaving
    # the project).
    annual_pmt = float(-npf.pmt(rate, tenor_years, principal)) if principal > 0 else 0.0
    for y in range(1, n_years + 1):
        if y <= tenor_years and balance > 1e-6:
            interest = balance * rate
            principal_repaid = annual_pmt - interest
            # Last payment in the tenor may overshoot due to rounding; clamp.
            if principal_repaid > balance:
                principal_repaid = balance
                annual_pmt_y = principal_repaid + interest
            else:
                annual_pmt_y = annual_pmt
            balance -= principal_repaid
            payments.append(annual_pmt_y)
            interests.append(interest)
            principals_repaid.append(principal_repaid)
            balances.append(max(0.0, balance))
        else:
            payments.append(0.0)
            interests.append(0.0)
            principals_repaid.append(0.0)
            balances.append(0.0)
    return DebtSchedule(
        principal=float(principal),
        rate_pct=rate_pct,
        tenor_years=int(tenor_years),
        n_years=int(n_years),
        payment_by_year=payments,
        interest_by_year=interests,
        principal_repaid_by_year=principals_repaid,
        closing_balance_by_year=balances,
    )


def _replacement_schedule(
    bess_kwh: float,
    project_start: pd.Timestamp,
    dev: DeveloperConfig,
    finance: FinanceConfig,
) -> dict[int, float]:
    """Return ``{replacement_year_1indexed: gross_capex_aud}`` for each replacement.

    A replacement is triggered at the end of every ``battery_life_years``
    while the project still has any remaining life — so for a 25y project
    with 10y batteries that's years 10 and 20. The replacement-year capex
    is looked up against the nominal $/kWh-storage time series at the CY
    that contains the start of the replacement year.
    """
    out: dict[int, float] = {}
    if bess_kwh < 1.0 or dev.battery_life_years <= 0:
        return out
    n_years = finance.project_life_years
    life = int(dev.battery_life_years)
    r = life
    while r < n_years:
        replacement_cy = cy_for(project_start + pd.DateOffset(years=r - 1))
        unit_cost = resolve_rate(dev.bess_replacement_cost_per_kwh_cy, replacement_cy)
        gross = bess_kwh * unit_cost
        # Salvage credit on the disposed battery — default zero. Salvage is
        # applied at the same $/kWh as the replacement (nominal).
        salvage = bess_kwh * unit_cost * (dev.salvage_value_pct / 100.0)
        out[r] = max(0.0, gross - salvage)
        r += life
    return out


def _sinking_fund_schedule(
    replacements: dict[int, float],
    n_years: int,
    accrual_window_years: int,
) -> tuple[list[float], list[float], dict[int, float]]:
    """Allocate sinking-fund contributions **evenly** across the
    ``accrual_window_years`` ending at each replacement year.

    Spreading the contribution evenly (instead of concentrating it in the
    years immediately before replacement) avoids spikes in investor /
    equity cashflow and keeps equity cashflow positive in more years.

    For each replacement at year R with amount A, the contribution in
    every year y in ``max(1, R - accrual_window_years + 1) .. R`` is
    ``A / window_actual`` where ``window_actual`` is the count of years
    in that range. When ``R >= accrual_window_years`` this is exactly
    ``A / accrual_window_years``; when the project (or the gap from the
    previous replacement) is shorter, the window truncates and the
    per-year contribution is correspondingly larger.

    Args:
      replacements: ``{replacement_year_1indexed: gross_capex_aud}``.
      n_years: project life in years (length of the returned arrays).
      accrual_window_years: number of years over which each replacement
        is funded — typically equal to ``battery_life_years``.

    Returns:
      ``(contribution_by_year, balance_by_year, shortfall_by_replacement_year)``
      where the first two are length ``n_years`` indexed 0..n_years-1
      for operating years 1..n_years. ``shortfall`` is always empty in
      this algorithm — even spread doesn't track shortfall (any
      single-year CF strain is visible in the investor CF itself).
    """
    contribution = [0.0] * n_years
    balance = [0.0] * n_years
    shortfall: dict[int, float] = {}
    if not replacements or accrual_window_years <= 0:
        return contribution, balance, shortfall

    sorted_years = sorted(replacements)
    prev_R = 0
    for R in sorted_years:
        amount = replacements[R]
        # Window: years (R - window + 1) .. R, clamped to (prev_R + 1) .. R
        # so subsequent replacements don't accrue into a window that's
        # already paid out.
        start_year = max(1, prev_R + 1, R - accrual_window_years + 1)
        window_size = R - start_year + 1
        if window_size <= 0:
            shortfall[R] = amount
            prev_R = R
            continue
        per_year = amount / float(window_size)
        for y in range(start_year, R + 1):
            idx = y - 1
            if 0 <= idx < n_years:
                contribution[idx] += per_year
        prev_R = R

    # Per-year balance: sum contributions until each withdrawal year, then
    # drop to zero (fund is fully drawn down by the replacement).
    running = 0.0
    repl_years = set(replacements)
    for idx in range(n_years):
        running += contribution[idx]
        if (idx + 1) in repl_years:
            running = max(0.0, running - replacements[idx + 1])
        balance[idx] = running
    return contribution, balance, shortfall


# ---------------------------------------------------------------------------
# PPA price-point construction
# ---------------------------------------------------------------------------


def _ppa_revenue_by_year(
    ppa_price: float,
    renewable_kwh_by_year: list[float],
    ppa_escalation_pct: float,
) -> list[float]:
    """ppa_revenue[y] = ppa_price * (1 + esc) ^ y * renewable_kwh_by_year[y].

    Year-1 is at index 0 — escalation factor is (1+esc)^0 = 1.0 in year 1,
    matching the codebase's ``_opex_year`` convention.
    """
    esc = ppa_escalation_pct / 100.0
    return [
        ppa_price * (1.0 + esc) ** y * renewable_kwh_by_year[y]
        for y in range(len(renewable_kwh_by_year))
    ]


def _amc_by_year(
    capex_aud: float, amc_pct: float, opex_escalation_pct: float, n_years: int
) -> list[float]:
    """Annual asset-management fee, base = original year-0 capex, CPI-escalated."""
    esc = opex_escalation_pct / 100.0
    base = capex_aud * amc_pct / 100.0
    return [base * (1.0 + esc) ** y for y in range(n_years)]


def _interp_rental_rate(scale: dict[float, float], absorption_pct: float) -> float:
    """Piecewise-linear licence rate ($/kWp/yr) for a solar absorption ratio (%).

    ``scale`` maps absorption% -> $/kWp/yr. Rates between tabulated points are
    linearly interpolated; below the lowest / above the highest tabulated
    absorption the rate clamps to that endpoint.
    """
    if not scale:
        return 0.0
    pts = sorted(scale.items())
    xs = [p[0] for p in pts]
    ys = [p[1] for p in pts]
    if absorption_pct <= xs[0]:
        return ys[0]
    if absorption_pct >= xs[-1]:
        return ys[-1]
    for i in range(1, len(xs)):
        if absorption_pct <= xs[i]:
            x0, x1, y0, y1 = xs[i - 1], xs[i], ys[i - 1], ys[i]
            t = (absorption_pct - x0) / (x1 - x0) if x1 > x0 else 0.0
            return y0 + t * (y1 - y0)
    return ys[-1]


@dataclass
class RooftopRent:
    """Year-1 rooftop rental the developer pays the landowner, plus detail."""
    by_year: list[float]
    year1_aud: float
    rate_per_kwp: float
    absorption_pct: float
    solar_kwp: float


def _rooftop_rent(cfg, dev: DeveloperConfig, finance: FinanceConfig) -> RooftopRent:
    """Compute the CPI-escalated rooftop rental schedule for one config.

    Rate = sliding-scale licence rate ($/kWp/yr) on the year-1 solar absorption
    ratio (self-consumed solar / solar generation), applied to installed solar
    DC (kWp) and escalated at ``rooftop_rental_escalation_pct`` across the
    project life. Solar-only / no-solar configs with zero generation pay $0.
    """
    n_years = finance.project_life_years
    if not getattr(dev, "rooftop_rental_enabled", False):
        return RooftopRent([0.0] * n_years, 0.0, 0.0, 0.0, 0.0)
    # Real ConfigFullResult.year1 always carries these; guard defensively so a
    # config with no solar data (e.g. the baseline no-system cell) pays $0.
    solar = getattr(cfg.year1, "solar", None)
    solar_kwp = float(getattr(solar, "dc_kw", 0.0) or 0.0) if solar is not None else 0.0
    gen = float(getattr(cfg.year1, "annual_solar_generation_kwh", 0.0) or 0.0)
    self_c = float(getattr(cfg.year1, "annual_solar_self_consumption_kwh", 0.0) or 0.0)
    if solar_kwp < 1.0 or gen <= 1e-9:
        return RooftopRent([0.0] * n_years, 0.0, 0.0, 0.0, solar_kwp)
    absorption_pct = 100.0 * self_c / gen
    rate = _interp_rental_rate(dev.rooftop_rental_scale_by_absorption_pct, absorption_pct)
    rent_y1 = rate * solar_kwp
    esc = dev.rooftop_rental_escalation_pct / 100.0
    by_year = [rent_y1 * (1.0 + esc) ** y for y in range(n_years)]
    return RooftopRent(by_year, rent_y1, rate, absorption_pct, solar_kwp)


def _build_price_point(
    ppa_price: float,
    *,
    cfg,
    dev: DeveloperConfig,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    debt_sched: DebtSchedule,
    replacements: dict[int, float],
    renewable_kwh_by_year: list[float],
    rooftop_rent_by_year: Optional[list[float]] = None,
) -> PPAPricePoint:
    capex = float(cfg.capex_aud)
    n_years = finance.project_life_years
    dev_fee = capex * dev.dev_fee_pct_of_capex / 100.0
    debt = capex * dev.ltc_pct / 100.0
    equity_contribution = (capex - debt) + dev_fee

    ppa_rev = _ppa_revenue_by_year(ppa_price, renewable_kwh_by_year, dev.ppa_escalation_pct)
    amc = _amc_by_year(capex, dev.amc_pct_of_capex_per_year, finance.opex_escalation_pct, n_years)
    rent = list(rooftop_rent_by_year) if rooftop_rent_by_year else [0.0] * n_years

    # Sinking-fund contributions: spread evenly across the battery-life
    # window ending at each replacement so equity CF stays positive in
    # more years. Independent of free cashflow (no FCF gating).
    sf_contrib, sf_balance, shortfall = _sinking_fund_schedule(
        replacements,
        n_years=n_years,
        accrual_window_years=dev.battery_life_years,
    )

    # Investor project cashflow (post-fees, post-sinking-fund). Each
    # year: PPA revenue − stage-1 OPEX − AMC − sinking-fund contribution.
    # The replacement-year withdrawal nets out against the fund balance,
    # so no separate deduction is needed in the cashflow.
    inv_cf: list[float] = [-(capex + dev_fee)]
    for y in range(n_years):
        cf = ppa_rev[y] - cfg.opex_by_year[y] - amc[y] - sf_contrib[y] - rent[y]
        if (y + 1) in replacements:
            cf -= shortfall.get(y + 1, 0.0)
        inv_cf.append(cf)

    # Equity cashflow: investor_cf minus debt service (only in years 1..tenor):
    eq_cf: list[float] = [-equity_contribution]
    for y in range(n_years):
        eq_cf.append(inv_cf[y + 1] - debt_sched.payment_by_year[y])

    # IRRs / yields:
    inv_irr = _fin.irr(inv_cf)
    eq_irr = _fin.irr(eq_cf)
    eq_irr_pct = (eq_irr * 100.0) if eq_irr is not None else None
    inv_irr_pct = (inv_irr * 100.0) if inv_irr is not None else None
    y1_eq_yield = (
        100.0 * eq_cf[1] / equity_contribution
        if equity_contribution > 1e-9 else None
    )
    avg_eq_yield = (
        100.0 * float(np.mean(eq_cf[1:])) / equity_contribution
        if equity_contribution > 1e-9 else None
    )

    # Customer-view metrics (year 1 only):
    baseline_y1 = float(cfg.year1.baseline_cost_year1)
    with_y1 = float(cfg.year1.with_system_cost_year1)
    ppa_y1 = ppa_rev[0]
    customer_savings_y1 = baseline_y1 - with_y1 - ppa_y1
    pct_reduction = (
        1.0 - (ppa_y1 + with_y1) / baseline_y1 if baseline_y1 > 1e-9 else 0.0
    )
    gp_y1 = float(getattr(cfg.year1, "renewable_product_cost_year1", 0.0) or 0.0)

    return PPAPricePoint(
        ppa_price_per_kwh=ppa_price,
        equity_irr_pct=eq_irr_pct,
        year1_equity_yield_pct=y1_eq_yield,
        avg_life_equity_yield_pct=avg_eq_yield,
        investor_project_irr_pct=inv_irr_pct,
        year1_customer_savings_aud=customer_savings_y1,
        pct_reduction_total_elec_cost=pct_reduction,
        year1_greenpower_aud=gp_y1,
        dev_fee_aud=dev_fee,
        dev_fee_pct_of_capex=dev.dev_fee_pct_of_capex,
        amc_year1_aud=amc[0] if amc else 0.0,
        amc_pct_of_capex_per_year=dev.amc_pct_of_capex_per_year,
        debt_aud=debt,
        equity_aud=equity_contribution,
        lvr_pct=(100.0 * debt / (debt + equity_contribution)) if (debt + equity_contribution) > 1e-9 else 0.0,
        investor_project_cashflows=inv_cf,
        debt_service_cashflows=[0.0] + list(debt_sched.payment_by_year),
        equity_cashflows=eq_cf,
        ppa_revenue_by_year=ppa_rev,
        amc_by_year=amc,
        rooftop_rent_by_year=rent,
        sinking_fund_contribution_by_year=sf_contrib,
        sinking_fund_balance_by_year=sf_balance,
        replacement_gross_capex_by_year=[
            replacements.get(y + 1, 0.0) for y in range(n_years)
        ],
        replacement_shortfall_by_year=[
            shortfall.get(y + 1, 0.0) for y in range(n_years)
        ],
    )


# ---------------------------------------------------------------------------
# PPA price bracket — ppa_max (closed form) and ppa_min (bisection on IRR)
# ---------------------------------------------------------------------------


def _ppa_max_for_customer_savings(
    year1_savings_aud: float, year1_renewable_kwh: float
) -> Optional[float]:
    """Largest PPA $/kWh where customer year-1 net savings ≥ 0.

    customer_net_y1 = baseline_y1 − with_system_y1 − PPA_y1 ≥ 0
                    = year1_savings_aud − ppa_price × renewable_y1 ≥ 0
    """
    if year1_renewable_kwh <= 1e-6 or year1_savings_aud <= 0:
        return None
    return year1_savings_aud / year1_renewable_kwh


def _equity_irr_at(
    ppa_price: float,
    *,
    cfg,
    dev: DeveloperConfig,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    debt_sched: DebtSchedule,
    replacements: dict[int, float],
    renewable_kwh_by_year: list[float],
    rooftop_rent_by_year: Optional[list[float]] = None,
) -> Optional[float]:
    pp = _build_price_point(
        ppa_price,
        cfg=cfg,
        dev=dev,
        finance=finance,
        project_start=project_start,
        debt_sched=debt_sched,
        replacements=replacements,
        renewable_kwh_by_year=renewable_kwh_by_year,
        rooftop_rent_by_year=rooftop_rent_by_year,
    )
    return pp.equity_irr_pct


def _ppa_min_for_irr_target(
    target_pct: float,
    *,
    cfg,
    dev: DeveloperConfig,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    debt_sched: DebtSchedule,
    replacements: dict[int, float],
    renewable_kwh_by_year: list[float],
    rooftop_rent_by_year: Optional[list[float]] = None,
    lo: float = 0.0001,
    hi: float = 5.0,
    iters: int = 64,
    tol_pct: float = 0.01,
) -> Optional[float]:
    """Bisect the PPA price that yields equity IRR == ``target_pct``.

    Returns None if the target is not reachable on [lo, hi]. Equity IRR is
    monotonically increasing in PPA price (more revenue → higher returns),
    so a standard bisection converges.
    """
    irr_lo = _equity_irr_at(
        lo, cfg=cfg, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, replacements=replacements,
        renewable_kwh_by_year=renewable_kwh_by_year,
        rooftop_rent_by_year=rooftop_rent_by_year,
    )
    irr_hi = _equity_irr_at(
        hi, cfg=cfg, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, replacements=replacements,
        renewable_kwh_by_year=renewable_kwh_by_year,
        rooftop_rent_by_year=rooftop_rent_by_year,
    )
    # Below threshold even at hi: target unreachable inside the bracket.
    if irr_hi is None or irr_hi < target_pct - tol_pct:
        return None
    # Already above target at lo: feasible at zero PPA → return lo.
    if irr_lo is not None and irr_lo >= target_pct - tol_pct:
        return lo
    a, b = lo, hi
    for _ in range(iters):
        m = 0.5 * (a + b)
        irr_m = _equity_irr_at(
            m, cfg=cfg, dev=dev, finance=finance, project_start=project_start,
            debt_sched=debt_sched, replacements=replacements,
            renewable_kwh_by_year=renewable_kwh_by_year,
            rooftop_rent_by_year=rooftop_rent_by_year,
        )
        if irr_m is None or irr_m < target_pct:
            a = m
        else:
            b = m
        if (b - a) < 1e-6:
            break
    return b


# ---------------------------------------------------------------------------
# Orchestrator
# ---------------------------------------------------------------------------


def compute_developer_analysis(
    cfg,
    project_start: pd.Timestamp,
    dev: DeveloperConfig,
    finance: FinanceConfig,
) -> DeveloperAnalysis:
    """Build the PPA-price sensitivity for a single positive-NPV config.

    Pre-condition: ``cfg.npv_aud > 0`` (caller's responsibility). Returns a
    ``DeveloperAnalysis`` with ``feasible=False`` and empty ``price_points``
    if the equity-IRR-floor PPA exceeds the customer-savings ceiling PPA.
    """
    notes: list[str] = []
    n_years = finance.project_life_years
    # Renewable kWh per operating year (length n_years).
    renewable_kwh_by_year = [
        float(getattr(k, "renewable_supplied_kwh", 0.0) or 0.0)
        for k in (cfg.annual_kpi_by_year or [])
    ]
    while len(renewable_kwh_by_year) < n_years:
        # Defensive pad — sweep pads annual_kpi_by_year on early break; if not
        # padded, repeat the last value or zero.
        renewable_kwh_by_year.append(
            renewable_kwh_by_year[-1] if renewable_kwh_by_year else 0.0
        )

    bess_kwh = float(cfg.year1.bess.energy_kwh)
    replacements = _replacement_schedule(bess_kwh, project_start, dev, finance)
    capex = float(cfg.capex_aud)
    debt = capex * dev.ltc_pct / 100.0
    debt_sched = _amortising_debt_schedule(debt, dev.debt_rate_pct, dev.debt_tenor_years, n_years)

    # Rooftop rental (developer -> landowner). A real operating cost that
    # lowers equity CF, so it raises the equity-IRR-floor PPA. We keep the
    # rent detail on every return path for disclosure.
    rent = _rooftop_rent(cfg, dev, finance)
    if rent.year1_aud > 0.0:
        notes.append(
            f"Rooftop rental: {rent.absorption_pct:.1f}% solar absorption -> "
            f"${rent.rate_per_kwp:.2f}/kWp/yr x {rent.solar_kwp:.0f} kWp = "
            f"${rent.year1_aud:,.0f}/yr (year 1, CPI-indexed)."
        )

    year1_savings = float(cfg.year1.savings_year1)
    year1_renewable = renewable_kwh_by_year[0] if renewable_kwh_by_year else 0.0
    ppa_max = _ppa_max_for_customer_savings(year1_savings, year1_renewable)
    if ppa_max is None:
        notes.append("No positive year-1 customer savings — no PPA price yields a non-negative customer position.")
        return DeveloperAnalysis(
            feasible=False, ppa_min_per_kwh=None, ppa_max_per_kwh=None,
            rooftop_rent_year1_aud=rent.year1_aud,
            rooftop_rent_rate_per_kwp=rent.rate_per_kwp,
            rooftop_absorption_pct=rent.absorption_pct,
            debt_schedule=debt_sched, replacement_years=sorted(replacements),
            replacement_capex_by_replacement_year=replacements, notes=notes,
        )

    # ppa_min: bisect against equity IRR target on [0, ppa_max_search_ceiling]
    # where ceiling is some headroom above ppa_max in case bisection wants to
    # confirm infeasibility cleanly. Rent lifts the floor, so search with a
    # ceiling generous enough to still bracket the with-rent solution.
    hi = max(ppa_max * 2.0, 1.0) + max(rent.rate_per_kwp, 0.0)  # headroom for rent
    ppa_min = _ppa_min_for_irr_target(
        dev.min_equity_irr_pct,
        cfg=cfg, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, replacements=replacements,
        renewable_kwh_by_year=renewable_kwh_by_year,
        rooftop_rent_by_year=rent.by_year,
        lo=0.0001, hi=hi,
    )
    # Comparison floor WITHOUT the rooftop rental — same bisection, zero rent.
    ppa_min_no_rent = _ppa_min_for_irr_target(
        dev.min_equity_irr_pct,
        cfg=cfg, dev=dev, finance=finance, project_start=project_start,
        debt_sched=debt_sched, replacements=replacements,
        renewable_kwh_by_year=renewable_kwh_by_year,
        rooftop_rent_by_year=None,
        lo=0.0001, hi=hi,
    )

    if ppa_min is None:
        notes.append(
            f"No PPA price up to ${hi:.2f}/kWh achieves the equity IRR floor "
            f"({dev.min_equity_irr_pct:.1f}%) once rooftop rental is included. "
            f"Sensitivity is empty."
        )
        return DeveloperAnalysis(
            feasible=False, ppa_min_per_kwh=None, ppa_max_per_kwh=float(ppa_max),
            ppa_min_per_kwh_no_rent=ppa_min_no_rent,
            rooftop_rent_year1_aud=rent.year1_aud,
            rooftop_rent_rate_per_kwp=rent.rate_per_kwp,
            rooftop_absorption_pct=rent.absorption_pct,
            debt_schedule=debt_sched, replacement_years=sorted(replacements),
            replacement_capex_by_replacement_year=replacements, notes=notes,
        )
    if ppa_min > ppa_max + 1e-6:
        notes.append(
            f"Equity-IRR-floor PPA with rental (${ppa_min:.4f}/kWh) exceeds "
            f"customer-savings-cap PPA (${ppa_max:.4f}/kWh). No price satisfies "
            f"both constraints. (Floor without rental: "
            f"${ppa_min_no_rent:.4f}/kWh.)" if ppa_min_no_rent is not None else
            f"Equity-IRR-floor PPA with rental (${ppa_min:.4f}/kWh) exceeds "
            f"customer-savings-cap PPA (${ppa_max:.4f}/kWh)."
        )
        return DeveloperAnalysis(
            feasible=False, ppa_min_per_kwh=float(ppa_min), ppa_max_per_kwh=float(ppa_max),
            ppa_min_per_kwh_no_rent=ppa_min_no_rent,
            rooftop_rent_year1_aud=rent.year1_aud,
            rooftop_rent_rate_per_kwp=rent.rate_per_kwp,
            rooftop_absorption_pct=rent.absorption_pct,
            debt_schedule=debt_sched, replacement_years=sorted(replacements),
            replacement_capex_by_replacement_year=replacements, notes=notes,
        )

    # Sample the PPA sensitivity with the EXACT bracket bounds as the first and
    # last points; interior points snap to the $0.0025/kWh lattice. This keeps
    # ppa_min (equity-IRR floor) and ppa_max (customer-savings cap) exact — the
    # end rows read as "just clears the hurdle" and "customer breaks even" — while
    # the interior prices are clean, evenly spaced multiples of the step. No gap
    # exceeds the step, and at least ppa_sensitivity_points samples are taken.
    step = float(getattr(dev, "ppa_sensitivity_max_step_per_kwh", 0.0025) or 0.0)
    if step <= 0.0:
        step = 0.0025
    eps = 1e-9
    first_interior = np.ceil(ppa_min / step) * step
    last_interior = np.floor(ppa_max / step) * step
    interior: list[float] = []
    if last_interior >= first_interior - eps:
        k = int(round((last_interior - first_interior) / step)) + 1
        interior = [
            float(round(v / step) * step)
            for v in (first_interior + step * np.arange(k))
        ]
    # Keep only interior points strictly inside the bracket so the exact
    # endpoints are never duplicated by a coincident lattice point.
    interior = [p for p in interior if ppa_min + eps < p < ppa_max - eps]
    prices_list = [float(ppa_min)] + interior + [float(ppa_max)]
    # Floor: if the bracket is too narrow to reach the minimum sample count on
    # the lattice, fall back to an even split between the exact bounds (interior
    # then no longer on the lattice, but the floor is honoured).
    floor_n = max(2, int(dev.ppa_sensitivity_points))
    if len(prices_list) < floor_n:
        prices_list = [float(v) for v in np.linspace(ppa_min, ppa_max, floor_n)]
    prices = np.array(prices_list, dtype=float)
    price_points = [
        _build_price_point(
            float(p),
            cfg=cfg, dev=dev, finance=finance, project_start=project_start,
            debt_sched=debt_sched, replacements=replacements,
            renewable_kwh_by_year=renewable_kwh_by_year,
            rooftop_rent_by_year=rent.by_year,
        )
        for p in prices
    ]
    return DeveloperAnalysis(
        feasible=True,
        ppa_min_per_kwh=float(ppa_min),
        ppa_max_per_kwh=float(ppa_max),
        ppa_min_per_kwh_no_rent=ppa_min_no_rent,
        rooftop_rent_year1_aud=rent.year1_aud,
        rooftop_rent_rate_per_kwp=rent.rate_per_kwp,
        rooftop_absorption_pct=rent.absorption_pct,
        price_points=price_points,
        debt_schedule=debt_sched,
        replacement_years=sorted(replacements),
        replacement_capex_by_replacement_year=replacements,
        notes=notes,
    )
