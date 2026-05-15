"""Year-1 evaluation. SPEC §7.3."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from typing import Literal

import pandas as pd

from ..bess.dispatch_lp import dispatch_lp
from ..bess.dispatch_rule import dispatch_rule
from ..cost_stack.stack import compute_cost_stack
from ..domain.types import (
    BESSConfig,
    CostStackInputs,
    SiteStandingData,
    SolarConfig,
)
from ..solar.model import year_ac_output


@dataclass
class Year1Result:
    config_id: str
    solar: SolarConfig
    bess: BESSConfig
    baseline_cost_year1: float
    with_system_cost_year1: float
    savings_year1: float
    network_cost_year1: float
    energy_cost_year1: float
    lgc_cost_year1: float
    stc_cost_year1: float
    ircr_cost_year1: float
    ess_cost_year1: float
    market_fees_cost_year1: float
    renewable_product_cost_year1: float
    losses_uplift_year1: float
    bess_charge_kwh: pd.Series
    bess_discharge_kwh: pd.Series
    bess_soc_kwh: pd.Series
    solar_ac_kwh: pd.Series
    grid_import_kwh: pd.Series
    grid_export_kwh: pd.Series
    renewable_penetration_year1: float
    annual_solar_generation_kwh: float
    annual_solar_self_consumption_kwh: float
    annual_solar_export_kwh: float
    annual_bess_throughput_kwh: float
    bess_cycles_year1: float
    monthly_peak_kva_with_system: dict
    dispatch_strategy: str
    runtime_seconds: float
    ircr_capacity_mw: float = 0.0  # capacity-adjusted MW used to allocate IRCR
    tariff: str = ""
    baseline_breakdown: dict = field(default_factory=dict)
    with_system_breakdown: dict = field(default_factory=dict)
    ircr_breakdown: dict = field(default_factory=dict)


def evaluate_year1(
    solar: SolarConfig,
    bess: BESSConfig,
    year1_load: pd.Series,
    year1_solar_profile: pd.Series,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    tariff: str,
    dispatch: Literal["rule", "lp"] = "rule",
    config_id: str = "cfg",
    pf: float = 0.9,
) -> Year1Result:
    t0 = time.perf_counter()
    # Solar AC, year 1 (no degradation)
    solar_ac = year_ac_output(year1_solar_profile, solar, year_index=0)
    solar_ac = solar_ac.reindex(year1_load.index, fill_value=0.0)
    # Baseline (no solar, no BESS)
    baseline = compute_cost_stack(year1_load, site, cost_inputs, tariff=tariff)
    # Marginal price proxy for the dispatcher (per kWh) — use the per-interval volumetric
    # cost from the baseline; this is roughly what a smart battery would see.
    price_per_kwh = baseline.per_interval["volumetric_total_aud"].div(year1_load.replace(0, 1e-9))
    if dispatch == "rule":
        # Pass IRCR window info so the rule dispatch can reserve SoC for
        # the Hot Season weekday peak window (most valuable single
        # discharge of the year — capped median MW drives IRCR cost).
        ircr_cfg = cost_inputs.ircr
        d = dispatch_rule(
            year1_load, solar_ac, bess,
            marginal_price_per_kwh=price_per_kwh,
            ircr_window_start_hhmm=ircr_cfg.window_proxy_override_start_hour or "17:00",
            ircr_window_end_hhmm=ircr_cfg.window_proxy_override_end_hour or "19:00",
        )
    else:
        d = dispatch_lp(year1_load, solar_ac, bess, marginal_price_per_kwh=price_per_kwh)
    # With-system cost
    with_sys = compute_cost_stack(
        d.grid_import_kwh,
        site,
        cost_inputs,
        tariff=tariff,
        export_kwh_30min=d.grid_export_kwh,
    )
    savings = baseline.total_aud - with_sys.total_aud
    # Renewable penetration: 1 − grid_import_from_external / load.
    # load = self-consumed-solar + bess_discharge_to_load + grid_import, so
    # the share NOT served by grid imports is the renewable share.
    total_load = float(year1_load.sum())
    grid_imp = float(d.grid_import_kwh.sum())
    pen = max(0.0, min(100.0, (1.0 - grid_imp / total_load) * 100.0)) if total_load > 0 else 0.0
    # Throughput / cycles
    throughput = float(d.discharge_kwh.sum())
    cycles = throughput / max(1e-9, bess.energy_kwh) if bess.energy_kwh > 0 else 0.0
    # Monthly kVA
    kw = d.grid_import_kwh * 2.0
    kva = kw / pf
    monthly_kva = kva.groupby([kva.index.year, kva.index.month]).max().to_dict()
    # IRCR capacity (in MW) — averaged across cap years if more than one is in scope.
    ircr_meth = with_sys.methodology.get("ircr", {})
    by_cap = ircr_meth.get("by_cap_year", {})
    if by_cap:
        # Capacity-adjusted MW = median_mw × tdl × total × (1 + srcc/100).
        caps = []
        for info in by_cap.values():
            caps.append(
                info["median_mw"]
                * info["tdl"]
                * info["total"]
                * (1.0 + info["srcc_pct"] / 100.0)
            )
        ircr_mw = float(sum(caps) / len(caps))
    else:
        ircr_mw = 0.0

    def _breakdown(res) -> dict:
        return {
            "energy": float(res.energy_aud),
            "network": float(res.network_aud),
            "ircr": float(res.ircr_aud),
            "ess": float(res.ess_aud),
            "market_fees": float(res.market_fees_aud),
            "lgc": float(res.lgc_aud),
            "stc": float(res.stc_aud),
            "renewable_product": float(res.renewable_product_aud),
            "losses_uplift": float(res.losses_uplift_aud),
            "export_revenue": -float(res.export_revenue_aud),
            "total": float(res.total_aud),
        }
    baseline_breakdown = _breakdown(baseline)
    with_system_breakdown = _breakdown(with_sys)

    return Year1Result(
        config_id=config_id,
        solar=solar,
        bess=bess,
        baseline_cost_year1=baseline.total_aud,
        with_system_cost_year1=with_sys.total_aud,
        savings_year1=savings,
        network_cost_year1=with_sys.network_aud,
        energy_cost_year1=with_sys.energy_aud,
        lgc_cost_year1=with_sys.lgc_aud,
        stc_cost_year1=with_sys.stc_aud,
        ircr_cost_year1=with_sys.ircr_aud,
        ess_cost_year1=with_sys.ess_aud,
        market_fees_cost_year1=with_sys.market_fees_aud,
        renewable_product_cost_year1=with_sys.renewable_product_aud,
        losses_uplift_year1=with_sys.losses_uplift_aud,
        bess_charge_kwh=d.charge_kwh,
        bess_discharge_kwh=d.discharge_kwh,
        bess_soc_kwh=d.soc_kwh,
        solar_ac_kwh=solar_ac,
        grid_import_kwh=d.grid_import_kwh,
        grid_export_kwh=d.grid_export_kwh,
        renewable_penetration_year1=pen,
        annual_solar_generation_kwh=float(solar_ac.sum()),
        annual_solar_self_consumption_kwh=float(
            (solar_ac - d.grid_export_kwh - d.charge_kwh).clip(lower=0.0).sum()
        ),
        annual_solar_export_kwh=float(d.grid_export_kwh.sum()),
        annual_bess_throughput_kwh=throughput,
        bess_cycles_year1=cycles,
        monthly_peak_kva_with_system=monthly_kva,
        dispatch_strategy=dispatch,
        runtime_seconds=time.perf_counter() - t0,
        ircr_capacity_mw=ircr_mw,
        tariff=tariff,
        baseline_breakdown=baseline_breakdown,
        with_system_breakdown=with_system_breakdown,
        ircr_breakdown=ircr_meth,
    )
