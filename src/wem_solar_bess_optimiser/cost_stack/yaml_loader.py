"""Load and validate the cost-stack YAML. SPEC §5A.3."""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pandas as pd
import yaml

from ..domain.types import (
    CostStackInputs,
    CapYearRateSeries,
    CYRateSeries,
    DeveloperConfig,
    EnergyPricing,
    ESSConfig,
    ExportPricingConfig,
    FYRateSeries,
    IRCRConfig,
    LGCConfig,
    LossesConfig,
    MarketFeesConfig,
    RenewableProductConfig,
    STCConfig,
    TOUWindowSeries,
)
from ..utils.intervals import (
    cap_year_end_for,
    cy_for,
    fy_end_for,
    resolve_rate,
)

SCHEMA_VERSION = 1


def _fy(d: dict[str, Any]) -> FYRateSeries:
    return FYRateSeries(
        unit=d.get("unit", "dimensionless"),
        escalation_rate_pct=float(d.get("escalation_rate_pct", 0.0)),
        by_fy_end={int(k): float(v) for k, v in d["by_fy_end"].items()},
    )


def _cy(d: dict[str, Any]) -> CYRateSeries:
    return CYRateSeries(
        unit=d.get("unit", "dimensionless"),
        escalation_rate_pct=float(d.get("escalation_rate_pct", 0.0)),
        by_cy={int(k): float(v) for k, v in d["by_cy"].items()},
    )


def _cap(d: dict[str, Any]) -> CapYearRateSeries:
    return CapYearRateSeries(
        unit=d.get("unit", "dimensionless"),
        escalation_rate_pct=float(d.get("escalation_rate_pct", 0.0)),
        by_cap_year_end={int(k): float(v) for k, v in d["by_cap_year_end"].items()},
    )


def load_cost_stack(
    path: str | Path,
    project_start: pd.Timestamp | None = None,
    project_life_years: int = 25,
) -> CostStackInputs:
    """Load + validate. Verifies every series can resolve over the project window."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8"))
    version = raw.get("schema_version")
    if version != SCHEMA_VERSION:
        raise ValueError(f"Unsupported schema_version {version} (expected {SCHEMA_VERSION})")
    # ENERGY
    e = raw["energy"]
    energy = EnergyPricing(
        mode=e["mode"],
        flat_rate_fy=_fy(e["flat_rate_fy"]) if e.get("flat_rate_fy") else None,
        tou_windows=(
            [
                TOUWindowSeries(
                    name=w["name"],
                    start_hhmm=w["start_hhmm"],
                    end_hhmm=w["end_hhmm"],
                    days_of_week=w["days_of_week"],
                    rate_fy=_fy(w["rate_fy"]),
                )
                for w in e["tou_windows"]
            ]
            if e.get("tou_windows")
            else None
        ),
    )
    export_pricing = ExportPricingConfig(feed_in_per_mwh_fy=_fy(raw["export_pricing"]["feed_in_per_mwh_fy"]))
    lgc = LGCConfig(
        rpp_pct_cy=_cy(raw["lgc"]["rpp_pct_cy"]),
        spot_price_cy=_cy(raw["lgc"]["spot_price_cy"]),
    )
    stc = STCConfig(
        stp_pct_cy=_cy(raw["stc"]["stp_pct_cy"]),
        spot_price_cy=_cy(raw["stc"]["spot_price_cy"]),
        phaseout_year=int(raw["stc"].get("phaseout_year", 2031)),
    )
    ircr_d = raw["ircr"]
    ircr = IRCRConfig(
        mode=ircr_d.get("mode", "actual_12_peak"),
        aemo_csv_url=ircr_d.get("aemo_csv_url", IRCRConfig.model_fields["aemo_csv_url"].default),
        cache_ttl_hours=int(ircr_d.get("cache_ttl_hours", 24)),
        tdl_ratio_cap=_cap(ircr_d["tdl_ratio_cap"]),
        total_ratio_cap=_cap(ircr_d["total_ratio_cap"]),
        rcp_dollars_per_mw_year_cap=_cap(ircr_d["rcp_dollars_per_mw_year_cap"]),
        srcc_pct_cap=_cap(ircr_d["srcc_pct_cap"]),
        window_proxy_override_start_hour=ircr_d.get("window_proxy_override_start_hour"),
        window_proxy_override_end_hour=ircr_d.get("window_proxy_override_end_hour"),
        window_proxy_top_n=int(ircr_d.get("window_proxy_top_n", 12)),
        window_proxy_median_factor=float(ircr_d.get("window_proxy_median_factor", 1.0)),
        future_peaks_strategy=ircr_d.get("future_peaks_strategy", "repeat_latest"),
        # Published SWIS peak trading intervals, keyed by cap-year end. Supplying
        # these is what lets the stack cost IRCR on the real peaks rather than
        # the window proxy; without them ``mode: actual_12_peak`` still falls
        # back, because there is no peak-interval feed wired up.
        user_supplied_future_peaks=(
            {int(k): [str(t) for t in v]
             for k, v in (ircr_d.get("user_supplied_future_peaks") or {}).items()}
            or None
        ),
    )
    ess = ESSConfig(rate_per_mwh_fy=_fy(raw["ess"]["rate_per_mwh_fy"]))
    market_fees = MarketFeesConfig(rate_per_mwh_fy=_fy(raw["market_fees"]["rate_per_mwh_fy"]))
    rp: RenewableProductConfig | None = None
    if raw.get("renewable_product"):
        rp_d = raw["renewable_product"]
        rp = RenewableProductConfig(
            mode=rp_d["mode"],
            premium_per_mwh_fy=_fy(rp_d["premium_per_mwh_fy"]) if rp_d.get("premium_per_mwh_fy") else None,
            free_windows=(
                [
                    TOUWindowSeries(
                        name=w["name"],
                        start_hhmm=w["start_hhmm"],
                        end_hhmm=w["end_hhmm"],
                        days_of_week=w["days_of_week"],
                        rate_fy=_fy(w.get("rate_fy", {"unit": "$/MWh", "by_fy_end": {2026: 0.0}})),
                    )
                    for w in rp_d.get("free_windows", [])
                ]
                if rp_d.get("free_windows")
                else None
            ),
        )
    losses = LossesConfig(
        apply_dlf_tlf_to_volumetric=bool(raw["losses"].get("apply_dlf_tlf_to_volumetric", True)),
        dlf_fy=_fy(raw["losses"]["dlf_fy"]),
        tlf_fy=_fy(raw["losses"]["tlf_fy"]),
    )
    dev: DeveloperConfig | None = None
    if raw.get("developer"):
        dv = raw["developer"]
        dev_kwargs: dict[str, Any] = dict(
            enabled=bool(dv.get("enabled", True)),
            dev_fee_pct_of_capex=float(dv.get("dev_fee_pct_of_capex", 5.0)),
            amc_pct_of_capex_per_year=float(dv.get("amc_pct_of_capex_per_year", 2.0)),
            battery_life_years=int(dv.get("battery_life_years", 10)),
            salvage_value_pct=float(dv.get("salvage_value_pct", 0.0)),
            ltc_pct=float(dv.get("ltc_pct", 50.0)),
            debt_rate_pct=float(dv.get("debt_rate_pct", 8.0)),
            debt_tenor_years=int(dv.get("debt_tenor_years", 10)),
            min_equity_irr_pct=float(dv.get("min_equity_irr_pct", 11.0)),
            ppa_escalation_pct=float(dv.get("ppa_escalation_pct", 2.5)),
            ppa_sensitivity_points=int(dv.get("ppa_sensitivity_points", 4)),
            ppa_sensitivity_max_step_per_kwh=float(
                dv.get("ppa_sensitivity_max_step_per_kwh", 0.0025)
            ),
            rooftop_rental_enabled=bool(dv.get("rooftop_rental_enabled", True)),
            rooftop_rental_escalation_pct=float(dv.get("rooftop_rental_escalation_pct", 2.5)),
            bess_replacement_cost_per_kwh_cy=_cy(dv["bess_replacement_cost_per_kwh_cy"]),
        )
        # Only override the model's default sliding scale when the YAML
        # actually supplies one (keys parse as floats: absorption% -> $/kWp/yr).
        _scale = dv.get("rooftop_rental_scale_by_absorption_pct") or {}
        if _scale:
            dev_kwargs["rooftop_rental_scale_by_absorption_pct"] = {
                float(k): float(v) for k, v in _scale.items()
            }
        dev = DeveloperConfig(**dev_kwargs)
    inputs = CostStackInputs(
        energy_pricing=energy,
        export_pricing=export_pricing,
        lgc=lgc,
        stc=stc,
        ircr=ircr,
        ess=ess,
        market_fees=market_fees,
        renewable_product=rp,
        losses=losses,
        developer=dev,
        system_assumptions=raw.get("system_assumptions"),
    )
    # Validate project window coverage:
    if project_start is not None:
        end = project_start + pd.DateOffset(years=project_life_years) - pd.Timedelta(minutes=30)
        _check_window(inputs, project_start, end)
    return inputs


def _check_window(inp: CostStackInputs, t0: pd.Timestamp, t1: pd.Timestamp) -> None:
    """Confirm every series can resolve any key in [t0, t1]."""
    fy_lo, fy_hi = fy_end_for(t0), fy_end_for(t1)
    cy_lo, cy_hi = cy_for(t0), cy_for(t1)
    cap_lo, cap_hi = cap_year_end_for(t0), cap_year_end_for(t1)
    # FY series
    if inp.energy_pricing.flat_rate_fy is not None:
        resolve_rate(inp.energy_pricing.flat_rate_fy, fy_lo)
        resolve_rate(inp.energy_pricing.flat_rate_fy, fy_hi)
    if inp.energy_pricing.tou_windows is not None:
        for w in inp.energy_pricing.tou_windows:
            resolve_rate(w.rate_fy, fy_lo)
            resolve_rate(w.rate_fy, fy_hi)
    resolve_rate(inp.export_pricing.feed_in_per_mwh_fy, fy_lo)
    resolve_rate(inp.export_pricing.feed_in_per_mwh_fy, fy_hi)
    resolve_rate(inp.ess.rate_per_mwh_fy, fy_lo)
    resolve_rate(inp.ess.rate_per_mwh_fy, fy_hi)
    resolve_rate(inp.market_fees.rate_per_mwh_fy, fy_lo)
    resolve_rate(inp.market_fees.rate_per_mwh_fy, fy_hi)
    resolve_rate(inp.losses.dlf_fy, fy_lo)
    resolve_rate(inp.losses.dlf_fy, fy_hi)
    resolve_rate(inp.losses.tlf_fy, fy_lo)
    resolve_rate(inp.losses.tlf_fy, fy_hi)
    if inp.renewable_product and inp.renewable_product.premium_per_mwh_fy:
        resolve_rate(inp.renewable_product.premium_per_mwh_fy, fy_lo)
        resolve_rate(inp.renewable_product.premium_per_mwh_fy, fy_hi)
    # CY series
    for s in (inp.lgc.rpp_pct_cy, inp.lgc.spot_price_cy, inp.stc.stp_pct_cy, inp.stc.spot_price_cy):
        resolve_rate(s, cy_lo)
        resolve_rate(s, cy_hi)
    # Cap-year
    for s in (
        inp.ircr.tdl_ratio_cap,
        inp.ircr.total_ratio_cap,
        inp.ircr.rcp_dollars_per_mw_year_cap,
        inp.ircr.srcc_pct_cap,
    ):
        resolve_rate(s, cap_lo)
        resolve_rate(s, cap_hi)
