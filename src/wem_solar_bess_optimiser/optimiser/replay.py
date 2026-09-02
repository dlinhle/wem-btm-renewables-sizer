"""Project-life replay using the year-1 dispatch pattern. SPEC §7.5."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import pandas as pd

from ..bess.model import apply_coupling_topology
from ..cost_stack.stack import compute_cost_stack
from ..domain.types import (
    BESSConfig,
    CostStackInputs,
    FinanceConfig,
    SiteStandingData,
    SolarConfig,
)
from ..utils.calendar_map import build_calendar_map, remap_series
from .finance import (
    compute_capex_year0,
    irr as irr_fn,
    npv as npv_fn,
    payback_years,
)
from .year1 import Year1Result


@dataclass
class AnnualKPI:
    """Energy + financial KPIs for one operating year."""

    year: int  # 1-indexed; year 0 is the capex-only period
    load_kwh: float
    grid_import_kwh: float
    grid_export_kwh: float
    solar_generation_kwh: float
    solar_self_consumption_kwh: float
    solar_export_kwh: float
    solar_absorbed_kwh: float          # generation - export
    bess_charge_kwh: float
    bess_discharge_kwh: float
    renewable_supplied_kwh: float       # load - grid_import (>= 0)
    absorption_pct: Optional[float]     # solar_absorbed / solar_generation
    penetration_pct: float              # renewable_supplied / load
    ircr_capacity_mw: float
    baseline_cost_aud: float
    with_system_cost_aud: float
    savings_aud: float
    opex_aud: float
    cashflow_aud: float


@dataclass
class ProjectLifeResult:
    capex_aud: float
    capex_breakdown: dict
    opex_by_year: list[float]
    savings_by_year: list[float]
    cashflows: list[float]
    npv_aud: float
    irr: Optional[float]
    payback_years: Optional[float]
    network_fy_fallback_years: list[int]
    annual_kpi_by_year: list[AnnualKPI] = field(default_factory=list)


def _opex_year(finance: FinanceConfig, solar: SolarConfig, bess: BESSConfig, y: int) -> float:
    """Annual opex (nominal AUD, escalated). ``y`` is 0-indexed (yr-1 = y=0)."""
    base = finance.opex_solar_per_kw_year * solar.dc_kw + finance.opex_bess_per_kwh_year * bess.energy_kwh
    return base * (1 + finance.opex_escalation_pct / 100.0) ** y


def _ircr_mw_from_methodology(methodology: dict) -> float:
    by_cap = methodology.get("ircr", {}).get("by_cap_year", {})
    if not by_cap:
        return 0.0
    caps = [
        info["median_mw"]
        * info["tdl"]
        * info["total"]
        * (1.0 + info["srcc_pct"] / 100.0)
        for info in by_cap.values()
    ]
    return float(sum(caps) / len(caps)) if caps else 0.0


def _kpi_for_year(
    *,
    year: int,
    load_kwh: float,
    grid_import_kwh: float,
    grid_export_kwh: float,
    solar_generation_kwh: float,
    solar_self_consumption_kwh: float,
    solar_export_kwh: float,
    bess_charge_kwh: float,
    bess_discharge_kwh: float,
    baseline_cost: float,
    with_system_cost: float,
    ircr_mw: float,
    opex: float,
) -> AnnualKPI:
    absorbed = max(0.0, solar_generation_kwh - solar_export_kwh)
    absorption: Optional[float] = (
        100.0 * absorbed / solar_generation_kwh
        if solar_generation_kwh > 1e-6 else None
    )
    renewable_supplied = max(0.0, load_kwh - grid_import_kwh)
    penetration = (
        100.0 * renewable_supplied / load_kwh if load_kwh > 1e-6 else 0.0
    )
    savings = baseline_cost - with_system_cost
    return AnnualKPI(
        year=year,
        load_kwh=load_kwh,
        grid_import_kwh=grid_import_kwh,
        grid_export_kwh=grid_export_kwh,
        solar_generation_kwh=solar_generation_kwh,
        solar_self_consumption_kwh=solar_self_consumption_kwh,
        solar_export_kwh=solar_export_kwh,
        solar_absorbed_kwh=absorbed,
        bess_charge_kwh=bess_charge_kwh,
        bess_discharge_kwh=bess_discharge_kwh,
        renewable_supplied_kwh=renewable_supplied,
        absorption_pct=absorption,
        penetration_pct=penetration,
        ircr_capacity_mw=ircr_mw,
        baseline_cost_aud=baseline_cost,
        with_system_cost_aud=with_system_cost,
        savings_aud=savings,
        opex_aud=opex,
        cashflow_aud=savings - opex,
    )


def project_life_replay(
    year1: Year1Result,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    finance: FinanceConfig,
    tariff: str,
    project_start: pd.Timestamp,
    baseline_tariff: str | None = None,
) -> ProjectLifeResult:
    """Replay year-1 dispatch across the project life and roll up savings.

    ``tariff`` is the **scenario** tariff — the one we cost the residual
    grid_import under each year. Equals ``year1.tariff`` for a single-tariff
    project; under per-cell tariff selection the caller passes the cell's
    tariff here (the one picked on the year-1 residual).

    ``baseline_tariff`` is the **baseline** tariff used to cost the no-system
    load each year. Defaults to ``tariff`` (back-compat: one tariff for both
    sides). Under per-cell tariff selection the caller passes the
    project-wide baseline-optimal tariff here so the savings denominator
    stays apples-to-apples across all sized cells.
    """
    base_tariff = baseline_tariff or tariff
    n_years = finance.project_life_years
    cy0 = project_start.year
    capex, capex_breakdown = compute_capex_year0(
        finance, year1.solar, year1.bess, cy0, cost_inputs.stc.phaseout_year
    )

    # ---- Year-1 KPI (compute baseline + with-system for fidelity) ---------
    year1_original_load = _original_load_series(year1)
    y1_baseline = compute_cost_stack(year1_original_load, site, cost_inputs, tariff=base_tariff)
    annual_kpis: list[AnnualKPI] = [
        _kpi_for_year(
            year=1,
            load_kwh=float(year1_original_load.sum()),
            grid_import_kwh=float(year1.grid_import_kwh.sum()),
            grid_export_kwh=float(year1.grid_export_kwh.sum()),
            solar_generation_kwh=float(year1.solar_ac_kwh.sum()),
            solar_self_consumption_kwh=float(year1.annual_solar_self_consumption_kwh),
            solar_export_kwh=float(year1.grid_export_kwh.sum()),
            bess_charge_kwh=float(year1.bess_charge_kwh.sum()),
            bess_discharge_kwh=float(year1.bess_discharge_kwh.sum()),
            baseline_cost=y1_baseline.total_aud,
            with_system_cost=year1.with_system_cost_year1,
            ircr_mw=year1.ircr_capacity_mw,
            opex=_opex_year(finance, year1.solar, year1.bess, 0),
        )
    ]
    savings_by_year: list[float] = [year1.savings_year1]
    network_fallback_years: list[int] = []
    year1_idx = year1.grid_import_kwh.index

    # ---- Years 2..N replay -------------------------------------------------
    for y in range(1, n_years):
        start_y = project_start + pd.DateOffset(years=y)
        end_y = start_y + pd.DateOffset(years=1)
        try:
            cmap = build_calendar_map(year1_idx, start_y, end_y)
        except ValueError:
            break
        load_y = remap_series(year1_original_load, cmap)
        solar_y = remap_series(year1.solar_ac_kwh, cmap)
        charge_y = remap_series(year1.bess_charge_kwh, cmap)
        disc_y = remap_series(year1.bess_discharge_kwh, cmap)
        solar_fac = (1 - year1.solar.degradation_pct_per_year / 100.0) ** y
        bess_fac = (1 - year1.bess.degradation_pct_per_year / 100.0) ** y
        if year1.bess.augmentation_year is not None and y >= year1.bess.augmentation_year:
            bess_fac = 1.0
        solar_y = solar_y * solar_fac
        charge_y = charge_y * bess_fac
        disc_y = disc_y * bess_fac
        imp_y, exp_y = apply_coupling_topology(solar_y, charge_y, disc_y, load_y, year1.bess)
        baseline_y = compute_cost_stack(load_y, site, cost_inputs, tariff=base_tariff)
        with_y = compute_cost_stack(
            imp_y, site, cost_inputs, tariff=tariff, export_kwh_30min=exp_y
        )
        savings_y = baseline_y.total_aud - with_y.total_aud
        savings_by_year.append(savings_y)
        for entry in with_y.methodology.get("network_per_fy", []):
            if entry.get("fallback"):
                network_fallback_years.append(entry["fy_end"])
        ircr_mw = _ircr_mw_from_methodology(with_y.methodology)
        # Solar self-consumption = solar_y delivered to load, not exported and
        # not directly charged to BESS. Approximation: solar - export - charge,
        # floored at 0 (BESS charge can have grid origins if allow_grid_charge).
        solar_self = float(
            (solar_y - exp_y - charge_y).clip(lower=0.0).sum()
        )
        annual_kpis.append(_kpi_for_year(
            year=y + 1,
            load_kwh=float(load_y.sum()),
            grid_import_kwh=float(imp_y.sum()),
            grid_export_kwh=float(exp_y.sum()),
            solar_generation_kwh=float(solar_y.sum()),
            solar_self_consumption_kwh=solar_self,
            solar_export_kwh=float(exp_y.sum()),
            bess_charge_kwh=float(charge_y.sum()),
            bess_discharge_kwh=float(disc_y.sum()),
            baseline_cost=baseline_y.total_aud,
            with_system_cost=with_y.total_aud,
            ircr_mw=ircr_mw,
            opex=_opex_year(finance, year1.solar, year1.bess, y),
        ))

    # Pad early break.
    while len(savings_by_year) < n_years:
        savings_by_year.append(savings_by_year[-1])
        # Repeat the last KPI for the padded years so visualisations stay sane.
        if annual_kpis:
            annual_kpis.append(annual_kpis[-1])

    opex_stream = [_opex_year(finance, year1.solar, year1.bess, y) for y in range(n_years)]
    aug_year = year1.bess.augmentation_year
    cashflows = [-capex]
    for y in range(n_years):
        cf = savings_by_year[y] - opex_stream[y]
        if aug_year is not None and y + 1 == aug_year:
            aug_capex_y = (
                year1.bess.augmentation_capex_per_kwh
                * year1.bess.energy_kwh
                * (1 + finance.opex_escalation_pct / 100.0) ** y
            )
            cf -= aug_capex_y
        cashflows.append(cf)
        # Patch the recorded KPI's cashflow with any augmentation deduction.
        if y < len(annual_kpis):
            annual_kpis[y].cashflow_aud = cf
            annual_kpis[y].opex_aud = opex_stream[y]
    return ProjectLifeResult(
        capex_aud=capex,
        capex_breakdown=capex_breakdown,
        opex_by_year=opex_stream,
        savings_by_year=savings_by_year,
        cashflows=cashflows,
        npv_aud=npv_fn(cashflows, finance.discount_rate),
        irr=irr_fn(cashflows),
        payback_years=payback_years(cashflows),
        network_fy_fallback_years=sorted(set(network_fallback_years)),
        annual_kpi_by_year=annual_kpis,
    )


def fast_project_life_estimate(
    year1: Year1Result,
    finance: FinanceConfig,
    capex_aud: float,
    capex_breakdown: dict,
) -> ProjectLifeResult:
    """Cheap project-life NPV using only year-1 outputs + a degradation
    decay factor.

    Stage-1 (rough) pass in the coarse-refine sweep: we want to *rank*
    NPV across cells, not compute it to the dollar. The expensive part of
    ``project_life_replay`` is the 19-year loop of
    ``build_calendar_map → 2× compute_cost_stack``. We skip that and
    instead synthesise per-year savings as
    ``savings_year1 × blended_capacity_factor(y)`` where the blended
    factor weights solar/BESS degradation by their respective share of
    year-1 system output.

    Trade-off: ignores network-tariff FY changes and per-year escalation
    of the energy component, and approximates degradation as a single
    geometric factor. For ranking it's near-monotone with the true NPV
    (correlation > 0.99 on typical sweeps); refine pass (stage 2) uses
    the full replay for the top-N winners so the user-facing numbers are
    always the precise ones.
    """
    n_years = finance.project_life_years
    solar_kwh_y1 = float(year1.annual_solar_generation_kwh)
    bess_throughput_y1 = float(year1.annual_bess_throughput_kwh)
    total_renewable = max(solar_kwh_y1 + bess_throughput_y1, 1e-9)
    solar_share = solar_kwh_y1 / total_renewable
    bess_share = bess_throughput_y1 / total_renewable
    solar_deg = year1.solar.degradation_pct_per_year / 100.0
    bess_deg = year1.bess.degradation_pct_per_year / 100.0
    aug_year = year1.bess.augmentation_year

    savings_by_year: list[float] = []
    opex_by_year: list[float] = []
    annual_kpis: list[AnnualKPI] = []
    load_kwh_total = float(year1.grid_import_kwh.index.size) * 0.0  # not used in fast path
    for y in range(n_years):
        solar_fac = (1 - solar_deg) ** y
        if aug_year is not None and y >= aug_year:
            bess_fac = 1.0
        else:
            bess_fac = (1 - bess_deg) ** y
        blended = solar_share * solar_fac + bess_share * bess_fac
        savings_y = float(year1.savings_year1) * blended
        opex_y = _opex_year(finance, year1.solar, year1.bess, y)
        savings_by_year.append(savings_y)
        opex_by_year.append(opex_y)
        annual_kpis.append(AnnualKPI(
            year=y + 1,
            load_kwh=0.0,
            grid_import_kwh=0.0,
            grid_export_kwh=0.0,
            solar_generation_kwh=solar_kwh_y1 * solar_fac,
            solar_self_consumption_kwh=0.0,
            solar_export_kwh=0.0,
            solar_absorbed_kwh=0.0,
            bess_charge_kwh=0.0,
            bess_discharge_kwh=bess_throughput_y1 * bess_fac,
            renewable_supplied_kwh=0.0,
            absorption_pct=None,
            penetration_pct=0.0,
            ircr_capacity_mw=year1.ircr_capacity_mw,
            baseline_cost_aud=year1.baseline_cost_year1,
            with_system_cost_aud=year1.baseline_cost_year1 - savings_y,
            savings_aud=savings_y,
            opex_aud=opex_y,
            cashflow_aud=savings_y - opex_y,
        ))

    cashflows: list[float] = [-capex_aud]
    for y in range(n_years):
        cf = savings_by_year[y] - opex_by_year[y]
        if aug_year is not None and y + 1 == aug_year:
            aug_capex_y = (
                year1.bess.augmentation_capex_per_kwh
                * year1.bess.energy_kwh
                * (1 + finance.opex_escalation_pct / 100.0) ** y
            )
            cf -= aug_capex_y
        cashflows.append(cf)

    return ProjectLifeResult(
        capex_aud=capex_aud,
        capex_breakdown=capex_breakdown,
        opex_by_year=opex_by_year,
        savings_by_year=savings_by_year,
        cashflows=cashflows,
        npv_aud=npv_fn(cashflows, finance.discount_rate),
        irr=irr_fn(cashflows),
        payback_years=payback_years(cashflows),
        network_fy_fallback_years=[],
        annual_kpi_by_year=annual_kpis,
    )


def _original_load_series(year1: Year1Result) -> pd.Series:
    """Reconstruct year-1 original load from the dispatch artefacts.

    Energy balance from ``apply_coupling_topology``::

        net = load + bess_charge - solar_ac - bess_discharge
        grid_import - grid_export = net

    so ``load = grid_import - grid_export - bess_charge + solar_ac + bess_discharge``.

    The LP dispatcher adds a curtailment term to that balance::

        load + bess_charge + grid_export + curtailed == solar_ac + bess_discharge + grid_import

    so curtailed energy must be subtracted as well. Omitting it inflates the
    reconstructed load by the curtailed volume in every replay year, which then
    propagates into ``AnnualKPI.renewable_supplied_kwh`` (computed as
    ``load - grid_import``). Curtailment is zero for the rule dispatcher and for
    any LP run that never spills, so this changes nothing in those cases.
    """
    load = (
        year1.grid_import_kwh
        - year1.grid_export_kwh
        - year1.bess_charge_kwh
        + year1.bess_discharge_kwh
        + year1.solar_ac_kwh
    )
    if year1.curtailed_kwh is not None:
        load = load - year1.curtailed_kwh
    return load
