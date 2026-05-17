"""Pydantic v2 domain types — SPEC §2 (with the §5.4.5 IRCRConfig override)."""
from __future__ import annotations

from datetime import datetime
from typing import Literal, Optional

from pydantic import BaseModel, Field, model_validator


# ---------------------------------------------------------------------------
# Site & load
# ---------------------------------------------------------------------------


class SiteStandingData(BaseModel):
    tni: str
    distance_to_substation_km: float = 0.0
    voltage: Literal["LV", "HV"] = "LV"
    customer_type: Literal["residential", "non-residential"] = "non-residential"
    current_tariff: str = "RT36"
    cmd_kVA: Optional[float] = None
    dlf: float = 1.05
    tlf: float = 1.00
    # Default 0.9 — used to estimate kVA from measured/derived kW when actual
    # kVA channel data is not supplied. Override per site when known.
    assumed_power_factor: float = 0.9


class LoadProfile(BaseModel):
    nmi: Optional[str] = None
    suffix: Optional[str] = None
    start: datetime
    end: datetime
    interval_minutes: int = 30
    source: Literal["nem12", "csv"]


# ---------------------------------------------------------------------------
# Solar & BESS
# ---------------------------------------------------------------------------


class SolarConfig(BaseModel):
    dc_kw: float
    inverter_kw: float
    coupling: Literal["AC", "DC"] = "AC"
    degradation_pct_per_year: float = 0.5
    soiling_and_other_derate: float = 0.97
    profile_source: Literal["user_csv", "pvgis", "nasa_power"] = "pvgis"
    location_lat: Optional[float] = None
    location_lon: Optional[float] = None
    tilt_deg: Optional[float] = None
    azimuth_deg: Optional[float] = 0.0

    @property
    def dc_ac_ratio(self) -> float:
        return self.dc_kw / self.inverter_kw if self.inverter_kw else 0.0


class BESSConfig(BaseModel):
    power_kw: float
    energy_kwh: float
    # One-way efficiency: charge IN at η, discharge OUT at 1/η. Round-trip
    # efficiency is η² = 0.92 (industry-standard "92% RTE"). We store the
    # one-way figure because that is what the SoC dynamics need directly.
    rte_one_way: float = 0.9591663046625438  # = sqrt(0.92)
    coupling: Literal["AC", "DC"] = "AC"
    # SoC bounds: 10 % to 90 % of nameplate → 80 % usable (industry standard
    # for warranty preservation on Li-ion C&I systems).
    soc_min: float = 0.10
    soc_max: float = 0.90
    initial_soc: float = 0.5
    degradation_pct_per_year: float = 2.0
    augmentation_year: Optional[int] = None
    augmentation_capex_per_kwh: float = 0.0
    export_allowed: bool = True
    export_cap_kw: Optional[float] = None
    allow_grid_charge: bool = False


# ---------------------------------------------------------------------------
# Time-series primitives (§5A)
# ---------------------------------------------------------------------------


class _RateSeriesBase(BaseModel):
    escalation_rate_pct: float = 0.0
    unit: str = "dimensionless"


class FYRateSeries(_RateSeriesBase):
    by_fy_end: dict[int, float]


class CYRateSeries(_RateSeriesBase):
    by_cy: dict[int, float]


class CapYearRateSeries(_RateSeriesBase):
    by_cap_year_end: dict[int, float]


# ---------------------------------------------------------------------------
# Cost-stack components
# ---------------------------------------------------------------------------


class TOUWindowSeries(BaseModel):
    name: str
    start_hhmm: str = Field(pattern=r"^\d{1,2}:\d{2}$")
    end_hhmm: str = Field(pattern=r"^\d{1,2}:\d{2}$")
    days_of_week: Literal["weekdays", "weekends", "all"] = "all"
    rate_fy: FYRateSeries


class EnergyPricing(BaseModel):
    mode: Literal["flat", "tou_peak_offpeak", "tou_custom"] = "tou_peak_offpeak"
    flat_rate_fy: Optional[FYRateSeries] = None
    tou_windows: Optional[list[TOUWindowSeries]] = None

    @model_validator(mode="after")
    def _check_consistency(self):
        if self.mode == "flat" and self.flat_rate_fy is None:
            raise ValueError("energy.mode=flat requires flat_rate_fy")
        if self.mode in ("tou_peak_offpeak", "tou_custom") and not self.tou_windows:
            raise ValueError(f"energy.mode={self.mode} requires tou_windows")
        return self


class ExportPricingConfig(BaseModel):
    feed_in_per_mwh_fy: FYRateSeries


class LGCConfig(BaseModel):
    rpp_pct_cy: CYRateSeries
    spot_price_cy: CYRateSeries


class STCConfig(BaseModel):
    stp_pct_cy: CYRateSeries
    spot_price_cy: CYRateSeries
    phaseout_year: int = 2031


class IRCRConfig(BaseModel):
    mode: Literal["actual_12_peak", "window_proxy"] = "actual_12_peak"
    aemo_csv_url: str = "https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv"
    aemo_csv_local_override: Optional[str] = None
    cache_ttl_hours: int = 24
    tdl_ratio_cap: CapYearRateSeries
    total_ratio_cap: CapYearRateSeries
    rcp_dollars_per_mw_year_cap: CapYearRateSeries
    srcc_pct_cap: CapYearRateSeries
    window_proxy_override_start_hour: Optional[str] = None
    window_proxy_override_end_hour: Optional[str] = None
    window_proxy_top_n: int = 12
    future_peaks_strategy: Literal["repeat_latest", "user_supplied"] = "repeat_latest"
    user_supplied_future_peaks: Optional[dict[int, list[str]]] = None


class ESSConfig(BaseModel):
    rate_per_mwh_fy: FYRateSeries


class MarketFeesConfig(BaseModel):
    rate_per_mwh_fy: FYRateSeries


class RenewableProductConfig(BaseModel):
    mode: Literal["premium_all_imports", "free_power_window"]
    premium_per_mwh_fy: Optional[FYRateSeries] = None
    free_windows: Optional[list[TOUWindowSeries]] = None


class LossesConfig(BaseModel):
    apply_dlf_tlf_to_volumetric: bool = True
    dlf_fy: FYRateSeries
    tlf_fy: FYRateSeries


class DeveloperConfig(BaseModel):
    """Third-party renewables-developer financial overlay (post-sizing).

    Layered on top of any sized config with positive stage-1 NPV: the
    developer funds capex, charges a $/kWh PPA on renewable energy supplied
    to load, takes a development fee and an annual asset-management fee,
    funds battery replacements from a sinking fund accrued evenly over the
    battery's life window before each replacement, raises non-recourse debt
    at constant P+I,
    and reports investor-project and equity returns.
    """
    enabled: bool = True
    dev_fee_pct_of_capex: float = 5.0            # year 0, equity-funded
    amc_pct_of_capex_per_year: float = 2.0       # CPI-escalated each year
    battery_life_years: int = 10
    salvage_value_pct: float = 0.0               # of replacement-year $/kWh
    ltc_pct: float = 50.0                        # debt / capex (not /(capex+dev_fee))
    debt_rate_pct: float = 8.0                   # all-in annual P+I rate
    debt_tenor_years: int = 10                   # constant P+I; zero thereafter
    min_equity_irr_pct: float = 11.0             # floor for ppa_min bisection
    ppa_escalation_pct: float = 2.5              # nominal $/kWh growth p.a.
    ppa_sensitivity_points: int = 11             # inclusive of min and max
    bess_replacement_cost_per_kwh_cy: CYRateSeries


class CostStackInputs(BaseModel):
    energy_pricing: EnergyPricing
    export_pricing: ExportPricingConfig
    lgc: LGCConfig
    stc: STCConfig
    ircr: IRCRConfig
    ess: ESSConfig
    market_fees: MarketFeesConfig
    losses: LossesConfig
    renewable_product: Optional[RenewableProductConfig] = None
    developer: Optional[DeveloperConfig] = None
    # Free-form "standard assumptions" surfaced by the report. Optional —
    # the cost-stack maths doesn't need this; it's purely for disclosure
    # (solar degradation, BESS SoC bounds, RTE, etc.).
    system_assumptions: Optional[dict] = None


# ---------------------------------------------------------------------------
# Finance & optimiser
# ---------------------------------------------------------------------------


class FinanceConfig(BaseModel):
    project_life_years: int = 25
    discount_rate: float = 0.105
    capex_solar_per_kw: float = 1600.0
    capex_bess_per_kwh: float = 500.0
    capex_bess_per_kw: float = 250.0
    capex_bos_fixed: float = 20_000.0
    opex_solar_per_kw_year: float = 15.0
    opex_bess_per_kwh_year: float = 8.0
    opex_escalation_pct: float = 2.5
    solar_stc_discount_per_kw: float = 250.0
    bess_stc_discount_per_kwh: float = 300.0
    base_fy_end: int = 2026


class OptimiserConfig(BaseModel):
    objective: Literal["max_npv_savings", "max_renewable_with_min_irr"] = "max_npv_savings"
    min_irr_for_renewable_obj: float = 0.10
    search_strategy: Literal["sweep", "lp", "bayesian"] = "sweep"
    solar_kw_range: tuple[float, float, float] = (0, 1000, 50)
    bess_kwh_range: tuple[float, float, float] = (0, 2000, 50)
    bess_power_strategy: Literal["fixed_c_rate", "fixed_kw", "sweep"] = "fixed_c_rate"
    bess_c_rate: float = 0.5
    bess_kw_range: Optional[tuple[float, float, float]] = None
    dc_ac_ratio: float = 1.3
    sizing_dispatch: Literal["rule", "lp"] = "rule"
    stage2_top_n: int = 20
    stage2_dispatch: Literal["rule", "lp", "match_sizing"] = "match_sizing"
    max_workers: int = 4
    # Two-stage coarse → refine sweep. Pass 1 evaluates a sparser grid
    # (step × ``coarse_step_multiplier``); pass 2 re-evaluates the original
    # fine grid only within a ``refine_window_steps`` × coarse-step box
    # around each of the top-N NPV-positive coarse winners. Cells already
    # evaluated in pass 1 are not re-run. Trades a small risk of missing
    # an optimum in a flat NPV valley between coarse points for a 30-50 %
    # reduction in cell count on typical batches.
    coarse_refine: bool = False
    coarse_step_multiplier: int = 4
    refine_top_n: int = 10
    refine_window_steps: int = 1
