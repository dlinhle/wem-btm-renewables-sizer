"""Line-by-line cost of grid-imported electricity for the synthesised mixed-use site.

Costs `synthesized_load_profile/load_profile_30min.csv` (35 apartments + cafe +
office + residential common; 286.1 MWh/yr; 115.9 kW peak) three ways:

  baseline     no solar, no BESS
  solar        28 kW DC / 25 kVA inverter rooftop PV
  solar_bess   the above plus a 70 kWh / 35 kW (0.5C) battery

and prints a full build-up of every charge line rather than a component total.

Price basis (see --price-year): the load window spans 1 Aug 2025 - 31 Jul 2026,
straddling FY2026 and FY2027. By default EVERY component - Western Power
network, retail energy, certificates, market fees and IRCR - is costed at
FY2026-27 rates, so the answer reads as "what would this site cost at current
prices". Pass --price-year 0 to fall back to the stock per-FY behaviour.

Writes outputs/synth_site_costing.json.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import subprocess
import sys
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Optional

import numpy as np
import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.bess.dispatch_lp import dispatch_lp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import network as nm  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import wp_tariff_reference as wp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.stack import (  # noqa: E402
    _matches_window,
    _series_per_interval_fy,
    compute_cost_stack,
    energy_cost_series,
    ess_cost_series,
    export_revenue_series,
    lgc_cost_series,
    market_fees_cost_series,
    renewable_product_cost_series,
    stc_cost_series,
)
from wem_solar_bess_optimiser.cost_stack.tariff_selection import (  # noqa: E402
    TARIFF_REGISTRY,
    is_eligible,
    summarise_load,
)
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig,
    CapYearRateSeries,
    CYRateSeries,
    EnergyPricing,
    FYRateSeries,
    SiteStandingData,
    SolarConfig,
    TOUWindowSeries,
)
from wem_solar_bess_optimiser.optimiser.year1 import _ircr_lp_signal  # noqa: E402
from wem_solar_bess_optimiser.solar.model import year_ac_output  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402
from wem_solar_bess_optimiser.utils.intervals import (  # noqa: E402
    cy_series,
    fy_end_series,
    resolve_rate,
)

DEFAULT_LOAD = REPO / "synthesized_load_profile" / "load_profile_30min.csv"
DEFAULT_YAML = REPO / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
DEFAULT_OUT = REPO / "outputs" / "synth_site_costing.json"

# Policy-paper 3-part retail TOU, $/MWh, first match wins (off-peak catch-all).
TOU_3PART = [
    ("peak", "15:00", "21:00", 153.0),
    ("shoulder", "08:00", "15:00", 101.0),
    ("offpeak", "00:00", "24:00", 133.9),
]

BAND_ORDER = ["on_peak", "shoulder", "off_peak", "overnight", "super_off_peak", "anytime"]
BAND_LABEL = {
    "on_peak": "on-peak",
    "shoulder": "shoulder",
    "off_peak": "off-peak",
    "overnight": "overnight",
    "super_off_peak": "super off-peak",
    "anytime": "anytime",
}
TOL = 0.01  # $ reconciliation tolerance


# ---------------------------------------------------------------------------
# Line items
# ---------------------------------------------------------------------------


@dataclass
class Line:
    section: str
    label: str
    aud: float
    qty: Optional[float] = None
    qty_unit: str = ""
    rate: Optional[float] = None
    rate_unit: str = ""
    note: str = ""
    kind: str = "charge"  # charge | subtotal | memo | total


# ---------------------------------------------------------------------------
# Inputs
# ---------------------------------------------------------------------------


COMPONENTS = ["apartments_kwh", "residential_common_kwh", "cafe_kwh", "office_kwh"]


def load_site_profile(path: Path, column: str,
                      apartment_uplift_pct: float = 0.0) -> tuple[pd.Series, dict]:
    """Read the synthesised profile, optionally uplifting the apartment component.

    Deliberately not ``api.load_profile`` / ``io.timeseries.load_csv``: those
    require a column literally named ``kWh`` and raise on this file's
    ``total_kwh`` / ``apartments_kwh`` schema. Timestamps carry a uniform
    ``+08:00`` offset, so the index is genuinely tz-aware and every downstream
    consumer reads hours as local AWST - which is what the Western Power TOU
    tables and the AEMO Hot Season window both want.

    ``apartment_uplift_pct`` addresses section 5 of the basis document: the
    reference complex runs centralised GAS hot water, so its apartment
    electricity understates an all-electric design. The uplift scales the
    apartment component only and rebuilds the total from the four components -
    it does not scale the total, because the components have different shapes
    and apartments peak in the evening, squarely inside the IRCR window.
    """
    df = uplifted_frame(path, apartment_uplift_pct, column)
    breakdown = {c: float(df[c].sum()) for c in COMPONENTS if c in df.columns}
    s = df["total_kwh" if apartment_uplift_pct else column].astype(float)
    s.name = "kWh"
    return s, breakdown


def uplifted_frame(path: Path, apartment_uplift_pct: float = 0.0,
                   column: str = "total_kwh") -> pd.DataFrame:
    """The profile as modelled: components scaled and ``total_kwh`` rebuilt.

    Shared by the costing run and ``scripts/uplift_load_profile.py`` so the
    exported CSV is byte-for-byte the series that was costed.
    """
    df = pd.read_csv(path, parse_dates=["timestamp"]).set_index("timestamp").sort_index()
    if not apartment_uplift_pct:
        if column not in df.columns:
            raise SystemExit(f"column {column!r} not in {path.name}: {list(df.columns)}")
        return df
    missing = [c for c in COMPONENTS if c not in df.columns]
    if missing:
        raise SystemExit(f"an apartment uplift needs the component columns; "
                         f"{path.name} is missing {missing}")
    if column != "total_kwh":
        raise SystemExit(f"an apartment uplift rebuilds the total from components, so "
                         f"the load column must be total_kwh (got {column!r})")
    out = df.copy()
    out["apartments_kwh"] = out["apartments_kwh"].astype(float) * (
        1.0 + apartment_uplift_pct / 100.0)
    out["total_kwh"] = out[COMPONENTS].astype(float).sum(axis=1)
    return out


def _retarget_fy(series: Optional[FYRateSeries], year: int) -> Optional[FYRateSeries]:
    if series is None:
        return None
    v = resolve_rate(series, year)
    keys = set(series.by_fy_end) | set(range(2024, 2036))
    return FYRateSeries(unit=series.unit, escalation_rate_pct=0.0,
                        by_fy_end={int(k): v for k in keys})


def _retarget_cy(series: Optional[CYRateSeries], year: int) -> Optional[CYRateSeries]:
    if series is None:
        return None
    v = resolve_rate(series, year)
    keys = set(series.by_cy) | set(range(2024, 2036))
    return CYRateSeries(unit=series.unit, escalation_rate_pct=0.0,
                        by_cy={int(k): v for k in keys})


def _retarget_cap(series: Optional[CapYearRateSeries], year: int) -> Optional[CapYearRateSeries]:
    if series is None:
        return None
    v = resolve_rate(series, year)
    keys = set(series.by_cap_year_end) | set(range(2024, 2036))
    return CapYearRateSeries(unit=series.unit, escalation_rate_pct=0.0,
                             by_cap_year_end={int(k): v for k in keys})


def _flat_series(value: float, unit: str) -> FYRateSeries:
    return FYRateSeries(unit=unit, escalation_rate_pct=0.0,
                        by_fy_end={y: value for y in range(2024, 2036)})


def _scale(series, factor: float):
    """Multiply every value in a rate series by ``factor``, type preserved.

    Only ever applied to money-denominated series - never to the dimensionless
    ratios (TDL, total ratio, DLF/TLF) or the percentage series (RPP, STP,
    SRCC), which are scheme parameters rather than prices.
    """
    if series is None or factor == 1.0:
        return series
    if isinstance(series, FYRateSeries):
        return series.model_copy(update={
            "by_fy_end": {k: v * factor for k, v in series.by_fy_end.items()}})
    if isinstance(series, CYRateSeries):
        return series.model_copy(update={
            "by_cy": {k: v * factor for k, v in series.by_cy.items()}})
    if isinstance(series, CapYearRateSeries):
        return series.model_copy(update={
            "by_cap_year_end": {k: v * factor
                                for k, v in series.by_cap_year_end.items()}})
    raise TypeError(f"cannot scale {type(series)!r}")


def apply_escalation(inp, esc: float):
    """Uniform price escalation across every money component of the stack.

    Applied on top of the pinned price year: the FY2026-27 price list is the
    latest vendored one, so a year-2 projection escalates from it rather than
    reading a price list that does not exist yet. Percentages and ratios are
    deliberately untouched - escalating RPP% or SRCC% would conflate scheme
    reform with inflation.
    """
    if esc == 1.0:
        return inp
    ep = inp.energy_pricing
    ep = ep.model_copy(update={
        "flat_rate_fy": _scale(ep.flat_rate_fy, esc),
        "tou_windows": ([w.model_copy(update={"rate_fy": _scale(w.rate_fy, esc)})
                         for w in ep.tou_windows] if ep.tou_windows else None),
    })
    rp = inp.renewable_product
    if rp is not None:
        rp = rp.model_copy(update={
            "premium_per_mwh_fy": _scale(rp.premium_per_mwh_fy, esc)})
    return inp.model_copy(update={
        "energy_pricing": ep,
        "export_pricing": inp.export_pricing.model_copy(update={
            "feed_in_per_mwh_fy": _scale(inp.export_pricing.feed_in_per_mwh_fy, esc)}),
        # LGC/STC: escalate the certificate spot price, not the liability %.
        "lgc": inp.lgc.model_copy(update={
            "spot_price_cy": _scale(inp.lgc.spot_price_cy, esc)}),
        "stc": inp.stc.model_copy(update={
            "spot_price_cy": _scale(inp.stc.spot_price_cy, esc)}),
        # IRCR: escalate the reserve capacity price, not TDL/total/SRCC.
        "ircr": inp.ircr.model_copy(update={
            "rcp_dollars_per_mw_year_cap": _scale(
                inp.ircr.rcp_dollars_per_mw_year_cap, esc)}),
        "ess": inp.ess.model_copy(update={
            "rate_per_mwh_fy": _scale(inp.ess.rate_per_mwh_fy, esc)}),
        "market_fees": inp.market_fees.model_copy(update={
            "rate_per_mwh_fy": _scale(inp.market_fees.rate_per_mwh_fy, esc)}),
        "renewable_product": rp,
    })


def build_cost_inputs(args):
    """Load the YAML template and apply the CLI overrides.

    The price-year retarget rewrites every rate series so all FY / CY /
    cap-year keys carry the target year's value. Materially this moves ESS
    ($1.50 -> $1.55/MWh), market fees ($0.50 -> $0.52/MWh) and - the one that
    matters - the IRCR parameters, since cap-year 2027 uses SRCC 21.25% and
    RCP $246,000/MW-yr against cap-year 2026's 26.00% and $240,000.
    """
    inp = load_cost_stack(args.yaml)
    upd: dict = {}

    # --- retail energy shape ---
    if args.retail_mode == "flat":
        upd["energy_pricing"] = EnergyPricing(
            mode="flat", flat_rate_fy=_flat_series(args.retail_flat_per_mwh, "$/MWh"),
        )
    elif args.retail_mode == "2part":
        ps, pe = args.retail_peak_window.split("-")
        upd["energy_pricing"] = EnergyPricing(
            mode="tou_custom",
            tou_windows=[
                TOUWindowSeries(name="peak", start_hhmm=ps, end_hhmm=pe,
                                days_of_week=args.retail_peak_days,
                                rate_fy=_flat_series(args.retail_peak_per_mwh, "$/MWh")),
                # Catch-all must come last: first match wins.
                TOUWindowSeries(name="off-peak", start_hhmm="00:00", end_hhmm="24:00",
                                days_of_week="all",
                                rate_fy=_flat_series(args.retail_offpeak_per_mwh, "$/MWh")),
            ],
        )
    elif args.retail_mode == "3part":
        upd["energy_pricing"] = EnergyPricing(
            mode="tou_custom",
            tou_windows=[
                TOUWindowSeries(name=n, start_hhmm=s, end_hhmm=e, days_of_week="all",
                                rate_fy=_flat_series(r, "$/MWh"))
                for n, s, e, r in TOU_3PART
            ],
        )

    # --- AEMO ESS and market fees ---
    # Both default to None: the YAML is the single source of truth. These flags
    # exist only to sensitivity-test a rate without editing the template.
    if args.ess_per_mwh is not None:
        upd["ess"] = inp.ess.model_copy(
            update={"rate_per_mwh_fy": _flat_series(args.ess_per_mwh, "$/MWh")})
    if args.market_fees_per_mwh is not None:
        upd["market_fees"] = inp.market_fees.model_copy(
            update={"rate_per_mwh_fy": _flat_series(args.market_fees_per_mwh, "$/MWh")})

    # --- GreenPower / renewable product premium ---
    if not args.greenpower and inp.renewable_product is not None:
        upd["renewable_product"] = inp.renewable_product.model_copy(
            update={"premium_per_mwh_fy": _flat_series(0.0, "$/MWh")},
        )

    # --- feed-in ---
    if args.fit_per_mwh is not None:
        upd["export_pricing"] = inp.export_pricing.model_copy(
            update={"feed_in_per_mwh_fy": _flat_series(args.fit_per_mwh, "$/MWh")},
        )

    # --- loss factors (SiteStandingData.dlf/.tlf are display-only) ---
    loss_upd: dict = {}
    if args.dlf is not None:
        loss_upd["dlf_fy"] = _flat_series(args.dlf, "dimensionless")
    if args.tlf is not None:
        loss_upd["tlf_fy"] = _flat_series(args.tlf, "dimensionless")
    if loss_upd:
        upd["losses"] = inp.losses.model_copy(update=loss_upd)

    inp = inp.model_copy(update=upd)
    esc = (1.0 + args.escalation_pct / 100.0) ** (args.year - 1)

    if not args.price_year:
        return apply_escalation(inp, esc)

    fy = int(args.price_year)
    cy = fy - 1          # FY2027 = Jul 2026 - Jun 2027 -> CY2026
    cap = fy             # cap-year end aligns with the FY end

    ep = inp.energy_pricing
    ep = ep.model_copy(update={
        "flat_rate_fy": _retarget_fy(ep.flat_rate_fy, fy),
        "tou_windows": (
            [w.model_copy(update={"rate_fy": _retarget_fy(w.rate_fy, fy)})
             for w in ep.tou_windows] if ep.tou_windows else None
        ),
    })
    rp = inp.renewable_product
    if rp is not None:
        rp = rp.model_copy(update={"premium_per_mwh_fy": _retarget_fy(rp.premium_per_mwh_fy, fy)})

    out = inp.model_copy(update={
        "energy_pricing": ep,
        "export_pricing": inp.export_pricing.model_copy(update={
            "feed_in_per_mwh_fy": _retarget_fy(inp.export_pricing.feed_in_per_mwh_fy, fy)}),
        "lgc": inp.lgc.model_copy(update={
            "rpp_pct_cy": _retarget_cy(inp.lgc.rpp_pct_cy, cy),
            "spot_price_cy": _retarget_cy(inp.lgc.spot_price_cy, cy)}),
        "stc": inp.stc.model_copy(update={
            "stp_pct_cy": _retarget_cy(inp.stc.stp_pct_cy, cy),
            "spot_price_cy": _retarget_cy(inp.stc.spot_price_cy, cy)}),
        "ircr": inp.ircr.model_copy(update={
            "tdl_ratio_cap": _retarget_cap(inp.ircr.tdl_ratio_cap, cap),
            "total_ratio_cap": _retarget_cap(inp.ircr.total_ratio_cap, cap),
            "rcp_dollars_per_mw_year_cap": _retarget_cap(
                inp.ircr.rcp_dollars_per_mw_year_cap, cap),
            "srcc_pct_cap": _retarget_cap(inp.ircr.srcc_pct_cap, cap)}),
        "ess": inp.ess.model_copy(update={
            "rate_per_mwh_fy": _retarget_fy(inp.ess.rate_per_mwh_fy, fy)}),
        "market_fees": inp.market_fees.model_copy(update={
            "rate_per_mwh_fy": _retarget_fy(inp.market_fees.rate_per_mwh_fy, fy)}),
        "renewable_product": rp,
        "losses": inp.losses.model_copy(update={
            "dlf_fy": _retarget_fy(inp.losses.dlf_fy, fy),
            "tlf_fy": _retarget_fy(inp.losses.tlf_fy, fy)}),
    })
    return apply_escalation(out, esc)


# ---------------------------------------------------------------------------
# Price signals for the LP
# ---------------------------------------------------------------------------


def volumetric_price_per_kwh(idx: pd.DatetimeIndex, inp) -> pd.Series:
    """Retail energy + certificate/market adders per kWh, DLFxTLF uplifted."""
    ones = pd.Series(1.0, index=idx)
    vol = (
        energy_cost_series(ones, inp)
        + lgc_cost_series(ones, inp)
        + stc_cost_series(ones, inp)
        + ess_cost_series(ones, inp)
        + market_fees_cost_series(ones, inp)
        + renewable_product_cost_series(ones, inp)
    )
    dlf = _series_per_interval_fy(inp.losses.dlf_fy, idx)
    tlf = _series_per_interval_fy(inp.losses.tlf_fy, idx)
    return vol * dlf * tlf if inp.losses.apply_dlf_tlf_to_volumetric else vol


def tou_labels(idx: pd.DatetimeIndex, tariff: str) -> pd.Series:
    """Vectorised equivalent of ``network.classify_tou`` over a whole year.

    ``classify_tou`` is a per-timestamp Python call; 17,520 of them per
    candidate tariff is the dominant cost of the tariff search. The 2x24
    lookup reproduces it exactly (weekday/weekend x hour is the entire
    classification - ``wp_tariff_reference`` carries no public-holiday
    calendar, SPEC section 888).
    """
    wd = wp.WEEKDAY_TOU[tariff]
    we = wp.WEEKEND_TOU[tariff]
    lut = np.array([list(wd), list(we)], dtype=object)
    is_we = (idx.dayofweek.values >= 5).astype(int)
    return pd.Series(lut[is_we, idx.hour.values], index=idx)


def network_price_per_kwh(idx: pd.DatetimeIndex, tariff: str, fy_end: int) -> pd.Series:
    """Per-interval network variable rate ($/kWh).

    The stock dispatcher price signal omits network TOU rates. Here that would
    leave the LP with no arbitrage shape at all - the template's retail leg is
    flat (both TOU windows sit at 122.1 $/MWh) - so the network leg is what
    actually drives the battery.
    """
    with nm.use_price_list_fy(fy_end):
        r = nm.get_tariff_rates(tariff)
    band_rate = {
        "on_peak": r.on_peak_c_per_kwh,
        "shoulder": r.shoulder_c_per_kwh,
        "off_peak": r.off_peak_c_per_kwh,
        "overnight": nm._rate_override(tariff, "overnight_c_per_kwh", r, 0.0),
        "super_off_peak": nm._rate_override(tariff, "super_off_peak_c_per_kwh", r, 0.0),
        "anytime": r.flat_c_per_kwh if r.flat_c_per_kwh is not None
        else (r.on_peak_c_per_kwh or r.off_peak_c_per_kwh),
    }
    if r.flat_c_per_kwh is not None:
        return pd.Series(r.flat_c_per_kwh / 100.0, index=idx)
    labels = tou_labels(idx, tariff)
    return labels.map(lambda b: (band_rate.get(b) or 0.0) / 100.0).astype(float)


# ---------------------------------------------------------------------------
# Network detail
# ---------------------------------------------------------------------------


def network_fy_slices(idx: pd.DatetimeIndex, price_year: int) -> list[int]:
    """FYs the network bill is split across (one entry when pinned)."""
    if price_year:
        return [int(price_year)]
    return [int(f) for f in sorted(fy_end_series(idx).unique())]


def network_detail(imp: pd.Series, tariff: str, site: SiteStandingData,
                   price_year: int, esc: float = 1.0) -> tuple[float, list[dict]]:
    """Full Western Power breakdown, one entry per billed FY.

    Mirrors ``compute_cost_stack``'s call into ``network_annual_cost`` argument
    for argument (stack.py:339-355) so the totals tie out, but keeps the
    ``NetworkCostBreakdown`` instead of collapsing it to a single number, and
    re-derives the per-TOU-band energy split that ``energy_aud`` lumps together.
    """
    zone = wp.pricing_zone_for_tni(site.tni or "WMUR")
    total = 0.0
    out: list[dict] = []
    fy = fy_end_series(imp.index)
    for f in network_fy_slices(imp.index, price_year):
        sub = imp if price_year else imp[fy.values == f]
        tot, br = nm.network_annual_cost(
            sub.to_frame(name="kWh"), tariff=tariff, fy_end=int(f),
            cmd_kVA=site.cmd_kVA,
            assumed_power_factor=site.assumed_power_factor,
            pricing_zone=zone,
            distance_to_substation_km=site.distance_to_substation_km or 0.0,
            tni=site.tni,
        )
        total += tot * esc

        with nm.use_price_list_fy(int(f)):
            r = nm.get_tariff_rates(tariff)
        bands: list[dict] = []
        if r.flat_c_per_kwh is not None:
            bands.append({"band": "flat", "kwh": float(sub.sum()),
                          "c_per_kwh": float(r.flat_c_per_kwh),
                          "aud": float(sub.sum() * r.flat_c_per_kwh / 100.0)})
        else:
            on = r.on_peak_c_per_kwh or 0.0
            off = r.off_peak_c_per_kwh or 0.0
            rates = {
                "on_peak": on,
                "shoulder": r.shoulder_c_per_kwh or 0.0,
                "off_peak": off,
                "overnight": nm._rate_override(tariff, "overnight_c_per_kwh", r, 0.0),
                "super_off_peak": nm._rate_override(tariff, "super_off_peak_c_per_kwh", r, 0.0),
                "anytime": on or off,
            }
            labels = tou_labels(sub.index, tariff)
            for band in BAND_ORDER:
                rate = rates[band]
                if rate is None or rate == 0:
                    continue
                kwh = float(sub[labels == band].sum())
                if kwh == 0.0:
                    continue  # band exists in the price list but not in this tariff's calendar
                bands.append({"band": band, "kwh": kwh, "c_per_kwh": float(rate) * esc,
                              "aud": kwh * float(rate) / 100.0 * esc})

        annual_mwh = float(sub.sum()) / 1000.0
        out.append({
            "fy_end": int(f),
            "price_list": f"{int(f) - 1}-{str(int(f))[2:]}",
            "escalation_applied": esc,
            "days": br.days,
            "annual_mwh": annual_mwh,
            "fixed_aud": br.fixed_aud * esc,
            "fixed_c_per_day": (r.fixed_c_per_day or 0.0) * esc,
            "energy_aud": br.energy_aud * esc,
            "bands": bands,
            "demand_aud": br.demand_aud * esc,
            "demand_basis": wp.demand_basis_for(tariff),
            "demand_unit": br.peak_unit,
            "demand_c_per_unit_day": (r.demand_c_per_kva_day or 0.0) * esc,
            "peak_demand_used": br.peak_demand_used,
            "tier_band": br.tier_band,
            "metering_aud": br.metering_aud * esc,
            "metering_c_per_day": wp.metering_c_per_day(tariff, annual_mwh) * esc,
            "metering_band": "over 50 MWh" if annual_mwh > 50.0 else "50 MWh or under",
            "length_charge_aud": br.length_charge_aud * esc,
            "admin_aud": br.admin_aud * esc,
            "rt8_lv_aud": br.rt8_lv_aud * esc,
            "enuc_aud": br.enuc_aud * esc,
            "discount_aud": br.discount_aud * esc,
            "total_aud": br.total_aud * esc,
            "monthly_demand": monthly_demand_table(sub, tariff, site.assumed_power_factor),
        })
    return total, out


def monthly_demand_table(imp: pd.Series, tariff: str, pf: float) -> list[dict]:
    """Per-month billed demand, reproducing ``_compute_demand_basis``.

    ``NetworkCostBreakdown.peak_demand_used`` is a DAYS-WEIGHTED MEAN of the
    monthly peaks for the monthly bases (network.py:358-368), not any single
    month's peak - so the monthly detail is the only way to see what the
    battery actually moved.
    """
    basis = wp.demand_basis_for(tariff)
    if basis == "none":
        return []
    unit = wp.demand_unit_for(tariff)
    series = (imp * 2.0) if unit == "kW" else (imp * 2.0 / pf)
    if basis == "monthly_on_peak_max":
        series = series.where(tou_labels(imp.index, tariff) == "on_peak", 0.0)
    elif basis == "annual_max":
        return [{"month": "annual", "peak": float(series.max()), "days": None, "unit": unit}]
    g = series.groupby([series.index.year, series.index.month])
    peaks, days = g.max(), g.count() / 48.0
    return [
        {"month": f"{int(y)}-{int(m):02d}", "peak": float(peaks.loc[(y, m)]),
         "days": float(days.loc[(y, m)]), "unit": unit}
        for (y, m) in peaks.index
    ]


def pick_tariff(imp: pd.Series, site: SiteStandingData, price_year: int,
                include_rt5_rt6: bool) -> tuple[str, list[dict]]:
    """Cheapest eligible business tariff, costed on the same basis as the bill.

    ``select_cheapest_tariff`` prices the whole series at a single FY, which
    diverges from ``compute_cost_stack``'s per-FY billing. Reusing the registry
    eligibility filter but costing through ``network_detail`` guarantees the
    chosen tariff is the one that is actually cheapest as billed.
    """
    ls = summarise_load(imp, site.assumed_power_factor)
    ladder: list[dict] = []
    for code, meta in TARIFF_REGISTRY.items():
        ok, reason = is_eligible(meta, site, ls, False, include_rt5_rt6)
        if not ok:
            ladder.append({"code": code, "eligible": False, "reason": reason, "aud": None})
            continue
        try:
            tot, _ = network_detail(imp, code, site, price_year)
        except Exception as exc:  # noqa: BLE001 - keep the ladder complete
            ladder.append({"code": code, "eligible": False,
                           "reason": f"costing failed: {exc}", "aud": None})
            continue
        ladder.append({"code": code, "eligible": True, "reason": reason, "aud": tot})
    priced = sorted([c for c in ladder if c["aud"] is not None], key=lambda c: c["aud"])
    if not priced:
        raise SystemExit("no eligible tariff could be costed")
    ladder.sort(key=lambda c: (c["aud"] is None, c["aud"] if c["aud"] is not None else 0.0))
    return priced[0]["code"], ladder


# ---------------------------------------------------------------------------
# Retail / IRCR line construction
# ---------------------------------------------------------------------------


def _energy_window_assignment(inp, idx: pd.DatetimeIndex) -> tuple[list[str], np.ndarray]:
    """First-match-wins window index per interval (mirrors _energy_rate_per_interval)."""
    if inp.energy_pricing.mode == "flat":
        return ["flat"], np.zeros(len(idx), dtype=int)
    names = [w.name for w in inp.energy_pricing.tou_windows]
    assigned = np.full(len(idx), -1, dtype=int)
    for i, w in enumerate(inp.energy_pricing.tou_windows):
        m = _matches_window(idx, w) & (assigned < 0)
        assigned[m] = i
    if (assigned < 0).any():
        raise ValueError("Energy TOU windows do not cover all intervals")
    return names, assigned


def _window_desc(inp, i: int) -> str:
    if inp.energy_pricing.mode == "flat":
        return "all intervals"
    w = inp.energy_pricing.tou_windows[i]
    dow = {"weekdays": "Mon-Fri", "weekends": "Sat-Sun", "all": "all days"}[w.days_of_week]
    if w.start_hhmm == "00:00" and w.end_hhmm in ("24:00", "00:00"):
        return f"{dow}, catch-all"
    return f"{dow} {w.start_hhmm}-{w.end_hhmm}"


def _group_lines(section: str, label_fmt, kwh: pd.Series, rate: pd.Series,
                 mult: pd.Series, groups: pd.Series, rate_unit: str) -> list[Line]:
    """Emit one line per (group, distinct rate) with post-loss dollars."""
    pre = kwh * rate / 1000.0
    post = pre * mult
    key = pd.Series(list(zip(groups.values, rate.round(6).values)), index=kwh.index)
    lines: list[Line] = []
    for (g, r) in dict.fromkeys(key):
        m = key == (g, r)
        lines.append(Line(section=section, label=label_fmt(g),
                          aud=float(post[m].sum()), qty=float(kwh[m].sum()),
                          qty_unit="kWh", rate=float(r), rate_unit=rate_unit,
                          note=f"pre-loss ${pre[m].sum():,.2f}"))
    return lines


def retail_lines(imp: pd.Series, inp) -> tuple[list[Line], dict]:
    idx = imp.index
    if inp.losses.apply_dlf_tlf_to_volumetric:
        dlf = _series_per_interval_fy(inp.losses.dlf_fy, idx)
        tlf = _series_per_interval_fy(inp.losses.tlf_fy, idx)
        mult = dlf * tlf
    else:
        dlf = tlf = pd.Series(1.0, index=idx)
        mult = pd.Series(1.0, index=idx)

    lines: list[Line] = []

    # --- energy, split by TOU window x resolved rate ---
    names, assigned = _energy_window_assignment(inp, idx)
    fy = fy_end_series(idx)
    if inp.energy_pricing.mode == "flat":
        rate = _series_per_interval_fy(inp.energy_pricing.flat_rate_fy, idx)
    else:
        rate = pd.Series(np.nan, index=idx)
        for i, w in enumerate(inp.energy_pricing.tou_windows):
            m = assigned == i
            by_fy = {int(f): resolve_rate(w.rate_fy, int(f)) for f in fy.unique()}
            rate[m] = fy.map(by_fy).values[m]
    groups = pd.Series([f"{names[i]} ({_window_desc(inp, i)})" for i in assigned], index=idx)
    lines += _group_lines("A", lambda g: f"Energy - {g}", imp, rate, mult, groups, "$/MWh")

    # --- certificates and market adders ---
    cy = cy_series(idx)
    lgc_rate = pd.Series(
        [resolve_rate(inp.lgc.rpp_pct_cy, int(c)) / 100.0
         * resolve_rate(inp.lgc.spot_price_cy, int(c)) for c in cy.values], index=idx)
    lines += _group_lines("A", lambda g: f"LGC liability ({g})", imp, lgc_rate, mult,
                          pd.Series([f"RPP {resolve_rate(inp.lgc.rpp_pct_cy, int(c)):.2f}% x "
                                     f"${resolve_rate(inp.lgc.spot_price_cy, int(c)):.2f}"
                                     for c in cy.values], index=idx), "$/MWh")

    stc_rate = pd.Series(
        [0.0 if int(c) >= inp.stc.phaseout_year else
         resolve_rate(inp.stc.stp_pct_cy, int(c)) / 100.0
         * resolve_rate(inp.stc.spot_price_cy, int(c)) for c in cy.values], index=idx)
    lines += _group_lines("A", lambda g: f"STC liability ({g})", imp, stc_rate, mult,
                          pd.Series([f"STP {resolve_rate(inp.stc.stp_pct_cy, int(c)):.2f}% x "
                                     f"${resolve_rate(inp.stc.spot_price_cy, int(c)):.2f}"
                                     for c in cy.values], index=idx), "$/MWh")

    ess_rate = _series_per_interval_fy(inp.ess.rate_per_mwh_fy, idx)
    lines += _group_lines("A", lambda g: "AEMO ESS", imp, ess_rate, mult,
                          pd.Series("ess", index=idx), "$/MWh")
    mkt_rate = _series_per_interval_fy(inp.market_fees.rate_per_mwh_fy, idx)
    lines += _group_lines("A", lambda g: "AEMO market fees", imp, mkt_rate, mult,
                          pd.Series("mkt", index=idx), "$/MWh")

    rp = inp.renewable_product
    if rp is not None and rp.mode == "premium_all_imports" and rp.premium_per_mwh_fy is not None:
        rp_rate = _series_per_interval_fy(rp.premium_per_mwh_fy, idx)
        note = "" if float(rp_rate.iloc[0]) > 0 else "excluded"
        ln = _group_lines("A", lambda g: "Renewable product premium (GreenPower)",
                          imp, rp_rate, mult, pd.Series("rp", index=idx), "$/MWh")
        for x in ln:
            x.note = note or x.note
        lines += ln

    pre_total = float(sum(
        (imp * r / 1000.0).sum()
        for r in (rate, lgc_rate, stc_rate, ess_rate, mkt_rate,
                  (_series_per_interval_fy(rp.premium_per_mwh_fy, idx)
                   if rp is not None and rp.mode == "premium_all_imports"
                   and rp.premium_per_mwh_fy is not None else pd.Series(0.0, index=idx)))
    ))
    post_total = float(sum(x.aud for x in lines))
    lines.append(Line("A", "Volumetric subtotal, pre-loss", pre_total, kind="subtotal"))
    lines.append(Line("A", f"DLF {dlf.iloc[0]:.4f} x TLF {tlf.iloc[0]:.4f} "
                           f"= {mult.iloc[0]:.6f} uplift",
                      post_total - pre_total, kind="memo",
                      note="memo only - the lines above are already post-loss"))
    lines.append(Line("A", "RETAIL SUPPLY SUBTOTAL (post-loss)", post_total, kind="subtotal"))
    return lines, {"pre_loss": pre_total, "post_loss": post_total,
                   "dlf": float(dlf.iloc[0]), "tlf": float(tlf.iloc[0])}


def network_lines(detail: list[dict], tariff: str) -> list[Line]:
    lines: list[Line] = []
    multi = len(detail) > 1
    for d in detail:
        tag = f" [FY{d['fy_end']}]" if multi else ""
        lines.append(Line("B", f"Daily supply charge{tag}", d["fixed_aud"],
                          qty=d["days"], qty_unit="days",
                          rate=d["fixed_c_per_day"], rate_unit="c/day"))
        for b in d["bands"]:
            lines.append(Line("B", f"Energy - {BAND_LABEL.get(b['band'], b['band'])}{tag}",
                              b["aud"], qty=b["kwh"], qty_unit="kWh",
                              rate=b["c_per_kwh"], rate_unit="c/kWh"))
        basis = d["demand_basis"]
        if basis == "none":
            lines.append(Line("B", f"Demand charge{tag}", 0.0,
                              note=f"n/a - {tariff} has no demand component", kind="charge"))
        else:
            lines.append(Line("B", f"Demand charge{tag}", d["demand_aud"],
                              qty=d["peak_demand_used"], qty_unit=d["demand_unit"],
                              rate=d["demand_c_per_unit_day"],
                              rate_unit=f"c/{d['demand_unit']}/day",
                              note=f"{basis}, x {d['days']} days, tier {d['tier_band']}"))
        lines.append(Line("B", f"Metering charge{tag}", d["metering_aud"],
                          qty=d["days"], qty_unit="days",
                          rate=d["metering_c_per_day"], rate_unit="c/day",
                          note=f"{d['annual_mwh']:.1f} MWh -> {d['metering_band']} band"))
        for key, label, why in [
            ("length_charge_aud", "Demand length charge",
             "n/a - peak below 1000 kVA / not RT5-RT8"),
            ("admin_aud", "RT7/RT8 administration charge", "n/a - not RT7/RT8"),
            ("rt8_lv_aud", "RT8 low-voltage component", "n/a - not RT8"),
            ("enuc_aud", "Excess network usage (ENUC)", "n/a - no contract max demand declared"),
        ]:
            v = float(d[key])
            lines.append(Line("B", f"{label}{tag}", v, note="" if v else why))
        v = float(d["discount_aud"])
        lines.append(Line("B", f"less: RT5/RT6 discount factor{tag}", -v if v else 0.0,
                          note="" if v else f"n/a - not applicable to {tariff}"))
        if multi:
            lines.append(Line("B", f"FY{d['fy_end']} network subtotal", d["total_aud"],
                              kind="subtotal"))
    lines.append(Line("B", "NETWORK SUBTOTAL", float(sum(d["total_aud"] for d in detail)),
                      kind="subtotal"))
    return lines


def ircr_lines(res, inp, price_year: int) -> tuple[list[Line], dict]:
    meth = res.methodology.get("ircr", {})
    by_cap = meth.get("by_cap_year", {})
    if not by_cap:
        return [Line("C", "Reserve capacity (IRCR)", 0.0,
                     note="no Hot Season intervals in the window")], {}
    cap_year = max(by_cap)  # the one carrying the Hot Season window
    d = by_cap[cap_year]
    eff = d["tdl"] * d["total"] * (1.0 + d["srcc_pct"] / 100.0) * d["rcp"]
    priced_at = int(price_year) if price_year else int(cap_year)
    lines = [
        Line("C", f"Median of top-{d['n_intervals']} grid-import intervals",
             0.0, qty=d["median_mw"], qty_unit="MW", kind="memo",
             note=f"window {d['window']} weekdays Dec-Mar, cap-year {cap_year}"),
        Line("C", "x Transmission distribution loss factor (TDL)", 0.0,
             qty=d["tdl"], qty_unit="ratio", kind="memo"),
        Line("C", "x Total ratio", 0.0, qty=d["total"], qty_unit="ratio", kind="memo"),
        Line("C", f"x (1 + SRCC {d['srcc_pct']:.2f}%)", 0.0,
             qty=1.0 + d["srcc_pct"] / 100.0, qty_unit="ratio", kind="memo"),
        Line("C", "= Individual reserve capacity requirement", 0.0,
             qty=d["capacity_mw"], qty_unit="MW", kind="memo"),
        Line("C", "IRCR charge", d["annual_cost_aud"],
             qty=d["capacity_mw"], qty_unit="MW", rate=d["rcp"], rate_unit="$/MW-yr",
             note=f"reserve capacity price, cap-year {priced_at} basis"),
        Line("C", f"effective ${eff:,.0f}/MW-yr of median peak MW", 0.0, kind="memo"),
    ]
    info = dict(d)
    info["effective_per_mw_yr"] = eff
    info["cap_year"] = int(cap_year)
    info["priced_at_cap_year"] = priced_at
    return lines, info


# ---------------------------------------------------------------------------
# Scenario
# ---------------------------------------------------------------------------


@dataclass
class Scenario:
    name: str
    label: str
    tariff: str
    tariff_ladder: list = field(default_factory=list)
    tariff_margin_pct: Optional[float] = None
    lines: list = field(default_factory=list)
    totals: dict = field(default_factory=dict)
    network_by_fy: list = field(default_factory=list)
    ircr: dict = field(default_factory=dict)
    memo: dict = field(default_factory=dict)
    problems: list = field(default_factory=list)


def run_scenario(name: str, label: str, load: pd.Series, solar_ac: pd.Series,
                 bess_kwh: float, bess_kw: float, allow_grid_charge: bool,
                 inp, site: SiteStandingData, args, site_load_kwh: float) -> Scenario:
    t0 = time.perf_counter()
    idx = load.index
    zero = pd.Series(0.0, index=idx)
    price_year = int(args.price_year) if args.price_year else 0
    sel_fy = price_year or int(fy_end_series(idx).max())
    esc = (1.0 + args.escalation_pct / 100.0) ** (args.year - 1)

    residual = (load - solar_ac).clip(lower=0.0)
    surplus = (solar_ac - load).clip(lower=0.0)
    vol_price = volumetric_price_per_kwh(idx, inp)

    def dispatch_and_cost(price_tariff: str):
        if bess_kwh > 0:
            cfg = BESSConfig(power_kw=bess_kw, energy_kwh=bess_kwh,
                             allow_grid_charge=allow_grid_charge)
            elig, lam, k = _ircr_lp_signal(idx, inp.ircr)
            price = vol_price + network_price_per_kwh(idx, price_tariff, sel_fy)
            d = dispatch_lp(residual, surplus, cfg, marginal_price_per_kwh=price,
                            ircr_price_per_kwh=lam, ircr_eligible=elig, ircr_top_k=k)
            imp_, exp_ = d.grid_import_kwh, d.grid_export_kwh
            ch_, dis_ = d.charge_kwh, d.discharge_kwh
        else:
            imp_, exp_ = residual, surplus
            ch_ = dis_ = zero
        if args.tariff:
            chosen, ladder = args.tariff, []
        else:
            chosen, ladder = pick_tariff(imp_, site, price_year, args.include_rt5_rt6)
        res_ = compute_cost_stack(imp_, site, inp, tariff=chosen,
                                  export_kwh_30min=exp_, include_network=False)
        # pick_tariff deliberately ranks on unescalated cost: uniform escalation
        # scales every candidate equally, so it cannot change the ranking.
        net_total, net_detail = network_detail(imp_, chosen, site, price_year, esc)
        return imp_, exp_, ch_, dis_, chosen, ladder, res_, net_total, net_detail

    # Pass 1 under the no-system tariff's price signal; if the residual selects a
    # different tariff the battery is optimising against the wrong TOU shape, so
    # re-dispatch once under the new signal and keep whichever bill is cheaper.
    if args.tariff:
        base_tariff = args.tariff
    else:
        base_tariff, _ = pick_tariff(residual, site, price_year, args.include_rt5_rt6)
    out = dispatch_and_cost(base_tariff)
    if bess_kwh > 0 and out[4] != base_tariff:
        second = dispatch_and_cost(out[4])
        if (second[6].total_aud + second[7]) < (out[6].total_aud + out[7]):
            out = second
    imp, exp, charge, discharge, tariff, ladder, res, net_total, net_detail = out

    a_lines, a_tot = retail_lines(imp, inp)
    b_lines = network_lines(net_detail, tariff)
    c_lines, ircr_info = ircr_lines(res, inp, price_year)
    export_rev = float(export_revenue_series(exp, inp).sum())
    d_lines = [Line("D", "Feed-in revenue", -export_rev if export_rev else 0.0,
                    qty=float(exp.sum()),
                    qty_unit="kWh",
                    rate=float(resolve_rate(inp.export_pricing.feed_in_per_mwh_fy, sel_fy)),
                    rate_unit="$/MWh",
                    note="no export at this site" if exp.sum() == 0 else "")]

    total = a_tot["post_loss"] + net_total + res.ircr_aud - export_rev
    imp_kwh = float(imp.sum())
    lines = a_lines + b_lines + c_lines + d_lines + [
        Line("=", "TOTAL ANNUAL COST OF GRID-IMPORTED ELECTRICITY", total, kind="total"),
    ]

    solar_gen = float(solar_ac.sum())
    scen = Scenario(
        name=name, label=label, tariff=tariff,
        tariff_ladder=ladder, lines=lines,
        network_by_fy=net_detail, ircr=ircr_info,
        totals={
            "retail_post_loss_aud": a_tot["post_loss"],
            "retail_pre_loss_aud": a_tot["pre_loss"],
            "losses_uplift_aud": a_tot["post_loss"] - a_tot["pre_loss"],
            "network_aud": net_total,
            "ircr_aud": float(res.ircr_aud),
            "export_revenue_aud": export_rev,
            "total_aud": total,
            "c_per_kwh_import": 100.0 * total / imp_kwh if imp_kwh else 0.0,
            "c_per_kwh_site_load": 100.0 * total / site_load_kwh,
            "energy_aud": float(res.energy_aud),
            "lgc_aud": float(res.lgc_aud), "stc_aud": float(res.stc_aud),
            "ess_aud": float(res.ess_aud), "market_fees_aud": float(res.market_fees_aud),
            "renewable_product_aud": float(res.renewable_product_aud),
        },
        memo={
            "grid_import_kwh": imp_kwh,
            "grid_export_kwh": float(exp.sum()),
            "peak_grid_import_kw": float(imp.max()) * 2.0,
            "peak_grid_import_kva": float(imp.max()) * 2.0 / site.assumed_power_factor,
            "solar_generation_kwh": solar_gen,
            "solar_self_consumed_kwh": solar_gen - float(surplus.sum()),
            "solar_surplus_kwh": float(surplus.sum()),
            "bess_throughput_kwh": float(discharge.sum()),
            "bess_charge_kwh": float(charge.sum()),
            "bess_equivalent_full_cycles": (
                float(discharge.sum()) / bess_kwh if bess_kwh else 0.0),
            # No terminal-SoC constraint: net drawdown of the opening charge.
            "bess_initial_soc_drawdown_kwh": (
                float(charge.sum()) * 0.0 if not bess_kwh else
                max(0.0, float(discharge.sum()) - float(charge.sum()) * 0.92)),
            "runtime_s": round(time.perf_counter() - t0, 2),
        },
    )
    scen.problems = reconcile(scen, res, net_detail)
    if ladder:
        priced = [c for c in ladder if c["aud"] is not None]
        if len(priced) > 1 and priced[0]["aud"] > 0:
            scen.tariff_margin_pct = 100.0 * (priced[1]["aud"] - priced[0]["aud"]) / priced[0]["aud"]
    return scen


def reconcile(scen: Scenario, res, net_detail: list[dict]) -> list[str]:
    p: list[str] = []
    a_sum = sum(x.aud for x in scen.lines if x.section == "A" and x.kind == "charge")
    a_ref = (res.energy_aud + res.lgc_aud + res.stc_aud + res.ess_aud
             + res.market_fees_aud + res.renewable_product_aud)
    if abs(a_sum - a_ref) > TOL:
        p.append(f"retail lines ${a_sum:,.2f} != cost-stack components ${a_ref:,.2f}")
    for d in net_detail:
        band_sum = sum(b["aud"] for b in d["bands"])
        if abs(band_sum - d["energy_aud"]) > TOL:
            p.append(f"FY{d['fy_end']} network band split ${band_sum:,.2f} "
                     f"!= energy_aud ${d['energy_aud']:,.2f}")
        recon = (d["fixed_aud"] + d["energy_aud"] + d["demand_aud"] + d["metering_aud"]
                 + d["length_charge_aud"] + d["admin_aud"] + d["rt8_lv_aud"]
                 + d["enuc_aud"] - d["discount_aud"])
        if abs(recon - d["total_aud"]) > TOL:
            p.append(f"FY{d['fy_end']} network components ${recon:,.2f} "
                     f"!= total ${d['total_aud']:,.2f}")
    b_sum = sum(x.aud for x in scen.lines if x.section == "B" and x.kind == "charge")
    b_ref = sum(d["total_aud"] for d in net_detail)
    if abs(b_sum - b_ref) > TOL:
        p.append(f"network lines ${b_sum:,.2f} != network total ${b_ref:,.2f}")
    grand = sum(x.aud for x in scen.lines if x.kind == "charge")
    if abs(grand - scen.totals["total_aud"]) > TOL:
        p.append(f"all lines ${grand:,.2f} != scenario total "
                 f"${scen.totals['total_aud']:,.2f}")
    return p


# ---------------------------------------------------------------------------
# Rendering
# ---------------------------------------------------------------------------


def _money(v: float) -> str:
    return f"{v:>13,.2f}"


SECTION_TITLE = {
    "A": "A.  RETAIL SUPPLY  (volumetric; DLF x TLF uplifted)",
    "B": "B.  NETWORK  -  Western Power {tariff}",
    "C": "C.  RESERVE CAPACITY  (IRCR, window proxy)",
    "D": "D.  EXPORT",
}


def render_buildup(scen: Scenario, site_load_kwh: float) -> str:
    imp_kwh = scen.memo["grid_import_kwh"]
    w = 118
    out = ["", "=" * w,
           f"  {scen.label.upper()}   -   tariff {scen.tariff}",
           "=" * w,
           f"  {'Line':<52} {'Quantity':>14} {'Rate':>14} {'$ AUD':>13} "
           f"{'c/kWh':>7}", "-" * w]
    section = None
    for ln in scen.lines:
        if ln.section != section:
            section = ln.section
            if section in SECTION_TITLE:
                out.append("")
                out.append("  " + SECTION_TITLE[section].format(tariff=scen.tariff))
        qty = "" if ln.qty is None else (
            f"{ln.qty:,.3f} {ln.qty_unit}" if abs(ln.qty) < 100 and ln.qty_unit != "kWh"
            else f"{ln.qty:,.1f} {ln.qty_unit}")
        rate = "" if ln.rate is None else f"{ln.rate:,.3f} {ln.rate_unit}"
        cpk = "" if (ln.kind == "memo" and ln.aud == 0) or not imp_kwh else \
            f"{100.0 * ln.aud / imp_kwh:>7.3f}"
        prefix = "    " if ln.kind == "charge" else "  = " if ln.kind == "subtotal" else "    "
        label = ln.label if ln.kind != "memo" else f"memo: {ln.label}"
        if ln.kind == "total":
            out.append("-" * w)
            prefix = "  "
        out.append(f"{prefix}{label:<52} {qty:>14} {rate:>14} {_money(ln.aud)} {cpk:>7}"
                   + (f"   {ln.note}" if ln.note else ""))
    out.append("-" * w)
    out.append(f"  {'c/kWh of grid import':<52} "
               f"{imp_kwh:>14,.0f} kWh {'':>10} {scen.totals['c_per_kwh_import']:>13,.2f}")
    out.append(f"  {'c/kWh of site load':<52} "
               f"{site_load_kwh:>14,.0f} kWh {'':>10} {scen.totals['c_per_kwh_site_load']:>13,.2f}")
    out.append("=" * w)
    return "\n".join(out)


def render_memo(scen: Scenario) -> str:
    m = scen.memo
    rows = [
        ("Grid import", f"{m['grid_import_kwh'] / 1000:,.2f} MWh"),
        ("Grid export", f"{m['grid_export_kwh'] / 1000:,.2f} MWh"),
        ("Peak grid import", f"{m['peak_grid_import_kw']:,.1f} kW "
                             f"({m['peak_grid_import_kva']:,.1f} kVA at pf 0.9)"),
        ("Solar generation (AC)", f"{m['solar_generation_kwh'] / 1000:,.2f} MWh"),
        ("Solar self-consumed", f"{m['solar_self_consumed_kwh'] / 1000:,.2f} MWh"),
        ("Solar surplus (to battery/export)", f"{m['solar_surplus_kwh'] / 1000:,.2f} MWh"),
        ("BESS discharge", f"{m['bess_throughput_kwh'] / 1000:,.2f} MWh"),
        ("BESS equivalent full cycles", f"{m['bess_equivalent_full_cycles']:,.0f} /yr"),
    ]
    return "\n".join(f"    {k:<40} {v}" for k, v in rows)


def render_tariff_ladder(scen: Scenario) -> str:
    if not scen.tariff_ladder:
        return "    (tariff pinned by --tariff)"
    out = []
    for c in scen.tariff_ladder:
        if c["aud"] is None:
            out.append(f"    {c['code']:<6} {'-':>13}   {c['reason']}")
        else:
            mark = " <- chosen" if c["code"] == scen.tariff else ""
            out.append(f"    {c['code']:<6} {c['aud']:>13,.2f}   network cost/yr{mark}")
    return "\n".join(out)


def render_comparison(scens: list[Scenario], site_load_kwh: float) -> str:
    keys = [
        ("retail_post_loss_aud", "Retail supply (post-loss)"),
        ("network_aud", "Network"),
        ("ircr_aud", "Reserve capacity (IRCR)"),
        ("export_revenue_aud", "less: feed-in revenue"),
        ("total_aud", "TOTAL"),
    ]
    w = 100
    head = f"  {'Component':<32}" + "".join(f"{s.label:>20}" for s in scens)
    out = ["", "=" * w, "  COMPARISON", "=" * w, head, "-" * w]
    for k, label in keys:
        sign = -1.0 if k == "export_revenue_aud" else 1.0
        row = f"  {label:<32}" + "".join(
            f"{sign * s.totals[k] + 0.0:>20,.0f}" for s in scens)
        out.append(row)
    out.append("-" * w)
    base = scens[0].totals["total_aud"]
    out.append(f"  {'Saving vs baseline':<32}" + "".join(
        f"{base - s.totals['total_aud']:>20,.0f}" for s in scens))
    out.append(f"  {'Saving vs baseline %':<32}" + "".join(
        f"{100.0 * (base - s.totals['total_aud']) / base:>19,.1f}%" for s in scens))
    out.append(f"  {'c/kWh of site load':<32}" + "".join(
        f"{s.totals['c_per_kwh_site_load']:>20,.2f}" for s in scens))
    out.append("=" * w)

    if len(scens) >= 3:
        b, s1, s2 = scens[0].totals, scens[1].totals, scens[2].totals
        out += ["", "  VALUE ATTRIBUTION  ($/yr vs baseline)", "-" * w,
                f"  {'Stream':<32}{'Solar':>20}{'BESS (incremental)':>20}{'Combined':>20}"]
        for k, label in [("retail_post_loss_aud", "Retail energy avoided"),
                         ("network_aud", "Network charges avoided"),
                         ("ircr_aud", "Reserve capacity avoided")]:
            out.append(f"  {label:<32}{b[k] - s1[k]:>20,.0f}"
                       f"{s1[k] - s2[k]:>20,.0f}{b[k] - s2[k]:>20,.0f}")
        out.append(f"  {'Feed-in revenue':<32}"
                   f"{s1['export_revenue_aud'] - b['export_revenue_aud']:>20,.0f}"
                   f"{s2['export_revenue_aud'] - s1['export_revenue_aud']:>20,.0f}"
                   f"{s2['export_revenue_aud'] - b['export_revenue_aud']:>20,.0f}")
        out.append("-" * w)
        out.append(f"  {'TOTAL':<32}{b['total_aud'] - s1['total_aud']:>20,.0f}"
                   f"{s1['total_aud'] - s2['total_aud']:>20,.0f}"
                   f"{b['total_aud'] - s2['total_aud']:>20,.0f}")
        out.append("=" * w)
    return "\n".join(out)


def render_ircr_peaks(scen: Scenario) -> str:
    peaks = scen.ircr.get("peak_intervals") or []
    if not peaks:
        return "    (none)"
    out = [f"    {'#':>2}  {'Interval (AWST)':<28}{'kWh':>10}{'MW':>10}"]
    for i, p in enumerate(peaks, 1):
        out.append(f"    {i:>2}  {p['ts']:<28}{p['kwh']:>10,.2f}{p['mw']:>10,.4f}")
    return "\n".join(out)


def render_monthly_demand(scen: Scenario) -> str:
    rows = []
    for d in scen.network_by_fy:
        for r in d["monthly_demand"]:
            rows.append((r["month"], r["peak"], r["unit"], r["days"]))
    if not rows:
        return f"    (no demand component on {scen.tariff})"
    out = [f"    {'Month':<10}{'Billed demand':>16}{'Days':>8}"]
    for month, peak, unit, days in rows:
        out.append(f"    {month:<10}{peak:>12,.2f} {unit:<3}"
                   f"{(days if days is not None else 0):>8,.0f}")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------


def _git(cmd: list[str]) -> str:
    try:
        return subprocess.run(["git", *cmd], cwd=REPO, capture_output=True,
                              text=True, timeout=15).stdout.strip()
    except Exception:  # noqa: BLE001
        return ""


def parse_args(argv=None):
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--load", type=Path, default=DEFAULT_LOAD)
    ap.add_argument("--load-column", default="total_kwh")
    ap.add_argument("--apartment-uplift-pct", type=float, default=0.0,
                    help="scale the apartments_kwh component by this %% and rebuild "
                         "the total, covering the all-electric hot-water load the "
                         "gas-heated reference complex does not carry")
    ap.add_argument("--yaml", type=Path, default=DEFAULT_YAML)
    ap.add_argument("--solar-dc-kw", type=float, default=28.0)
    ap.add_argument("--solar-inverter-kw", type=float, default=25.0,
                    help="SolarConfig.inverter_kw is kW; a 25 kVA inverter at pf 1.0")
    ap.add_argument("--azimuth", type=int, default=0, help="0 = north")
    ap.add_argument("--soiling-derate", type=float, default=0.97)
    ap.add_argument("--bess-kwh", type=float, default=70.0)
    ap.add_argument("--bess-kw", type=float, default=None,
                    help="default = bess_kwh/2 (0.5C)")
    ap.add_argument("--grid-charge", action=argparse.BooleanOptionalAction, default=True)
    ap.add_argument("--tariff", default=None, help="pin a tariff instead of auto-selecting")
    ap.add_argument("--include-rt5-rt6", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument("--price-year", type=int, default=2027,
                    help="cost everything at this FY end; 0 = stock per-FY behaviour")
    ap.add_argument("--retail-mode", choices=["template", "flat", "2part", "3part"],
                    default="template",
                    help="template = YAML as-is (2 windows, both 122.1 $/MWh, i.e. "
                         "effectively flat); 2part = configurable peak/off-peak")
    ap.add_argument("--retail-flat-per-mwh", type=float, default=122.1)
    ap.add_argument("--retail-peak-per-mwh", type=float, default=153.0)
    ap.add_argument("--retail-offpeak-per-mwh", type=float, default=101.0)
    ap.add_argument("--retail-peak-window", default="15:00-21:00",
                    help="peak window as HH:MM-HH:MM (2part mode)")
    ap.add_argument("--retail-peak-days", choices=["all", "weekdays", "weekends"],
                    default="all")
    ap.add_argument("--ess-per-mwh", type=float, default=None,
                    help="AEMO ESS $/MWh; default None = use the YAML")
    ap.add_argument("--market-fees-per-mwh", type=float, default=None,
                    help="AEMO market fees $/MWh; default None = use the YAML")
    ap.add_argument("--greenpower", action=argparse.BooleanOptionalAction, default=False)
    ap.add_argument("--fit-per-mwh", type=float, default=None)
    ap.add_argument("--year", type=int, default=1,
                    help="project year (1 = as-commissioned). Year N escalates every "
                         "price by --escalation-pct compounded N-1 times and degrades "
                         "the solar and battery by N-1 years")
    ap.add_argument("--escalation-pct", type=float, default=2.5,
                    help="uniform annual price escalation for --year > 1")
    ap.add_argument("--bess-degradation-pct", type=float, default=2.0,
                    help="BESS capacity loss per year (matches BESSConfig default)")
    ap.add_argument("--solar-degradation-pct", type=float, default=0.5,
                    help="PV output loss per year (matches SolarConfig default)")
    ap.add_argument("--tni", default="WMUR")
    ap.add_argument("--voltage", choices=["LV", "HV"], default="LV")
    ap.add_argument("--power-factor", type=float, default=0.9)
    ap.add_argument("--dlf", type=float, default=None)
    ap.add_argument("--tlf", type=float, default=None)
    ap.add_argument("--out", type=Path, default=DEFAULT_OUT)
    ap.add_argument("--json-only", action="store_true")
    return ap.parse_args(argv)


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    args = parse_args(argv)
    t0 = time.perf_counter()
    if args.bess_kw is None:
        args.bess_kw = args.bess_kwh / 2.0

    # Forward projection. Solar degradation is applied by year_ac_output via
    # year_index; BESS degradation shrinks both energy and power so the C-rate
    # holds, matching how optimiser/replay.py scales its charge/discharge
    # series by (1 - degradation_pct_per_year/100) ** y.
    yr = max(1, int(args.year))
    bess_deg = (1.0 - args.bess_degradation_pct / 100.0) ** (yr - 1)
    bess_kwh_y = args.bess_kwh * bess_deg
    bess_kw_y = args.bess_kw * bess_deg

    load, components = load_site_profile(args.load, args.load_column,
                                         args.apartment_uplift_pct)
    idx = load.index
    site_load_kwh = float(load.sum())
    inp = build_cost_inputs(args)
    site = SiteStandingData(tni=args.tni, voltage=args.voltage,
                            assumed_power_factor=args.power_factor)

    # Solar: Helioscope 100 kWp DC / 80 kW AC base profile, normalised to
    # kWh/kW DC and re-indexed onto the load year by (month, day, hour, minute).
    if args.solar_dc_kw > 0:
        profile = helioscope_profile(args.azimuth, target_index=idx)
        solar_cfg = SolarConfig(dc_kw=args.solar_dc_kw, inverter_kw=args.solar_inverter_kw,
                                soiling_and_other_derate=args.soiling_derate,
                                degradation_pct_per_year=args.solar_degradation_pct,
                                profile_source="user_csv")
        solar_ac = year_ac_output(profile, solar_cfg,
                                  year_index=yr - 1).reindex(idx, fill_value=0.0)
        az_used = int(profile.attrs.get("azimuth_used", args.azimuth))
        yield_per_kwp = float(profile.sum())
    else:
        solar_ac = pd.Series(0.0, index=idx)
        az_used, yield_per_kwp = args.azimuth, 0.0
    zero_solar = pd.Series(0.0, index=idx)

    warnings: list[str] = []
    surplus_kwh = float((solar_ac - load).clip(lower=0.0).sum())
    # dispatch_lp pins s[0] from initial_soc but imposes no terminal-SoC
    # constraint, so the battery may end the year empty: (initial_soc-soc_min)
    # x nameplate is a one-off endowment the LP can monetise. Irrelevant next
    # to a full year of grid-charged throughput, but it becomes 100% of the
    # benefit when charging is impossible.
    endowment_kwh = bess_kwh_y * (0.5 - 0.10)
    if args.bess_kwh > 0 and not args.grid_charge and surplus_kwh < 1.0:
        warnings.append(
            f"--no-grid-charge with {surplus_kwh:,.0f} kWh surplus solar: the LP "
            f"constrains charge <= surplus, so the battery can never recharge. Any "
            f"saving shown comes solely from discharging the {endowment_kwh:,.0f} kWh "
            f"initial-SoC endowment (dispatch_lp sets no terminal-SoC constraint) - "
            f"a one-off, not a recurring annual benefit.")

    scens = [run_scenario("baseline", "Baseline", load, zero_solar, 0.0, 0.0,
                          False, inp, site, args, site_load_kwh)]
    if args.solar_dc_kw > 0:
        scens.append(run_scenario(
            "solar", f"Solar {args.solar_dc_kw:g} kW", load, solar_ac, 0.0, 0.0,
            False, inp, site, args, site_load_kwh))
    if args.bess_kwh > 0:
        scens.append(run_scenario(
            "solar_bess", f"Solar + {args.bess_kwh:g} kWh BESS", load, solar_ac,
            bess_kwh_y, bess_kw_y, args.grid_charge, inp, site, args, site_load_kwh))

    # Monotonicity across scenarios (LP tolerance).
    for a, b in zip(scens, scens[1:]):
        if b.totals["total_aud"] > a.totals["total_aud"] + 5.0:
            b.problems.append(
                f"{b.name} bill ${b.totals['total_aud']:,.0f} exceeds "
                f"{a.name} ${a.totals['total_aud']:,.0f}")
    bess = next((s for s in scens if s.name == "solar_bess"), None)
    # Grid-charging in super-off-peak can push overnight import above the
    # site's own peak. On a tariff with no demand component that is free, but
    # it is a connection-capacity question for a proposed development and it
    # would be expensive on a demand-billed tariff. Surface it either way.
    if bess is not None:
        base_peak = scens[0].memo["peak_grid_import_kw"]
        new_peak = bess.memo["peak_grid_import_kw"]
        if new_peak > base_peak + 0.5:
            warnings.append(
                f"BESS grid-charging raises peak grid import from {base_peak:,.1f} kW "
                f"to {new_peak:,.1f} kW (+{100.0 * (new_peak / base_peak - 1):.0f}%). "
                f"Free on {bess.tariff} (no demand charge) but it sizes the connection, "
                f"and would be billed on a demand tariff. Constrain charge power if "
                f"the connection is capacity-limited.")
    if bess is not None and bess.ircr:
        # Compare against the immediately preceding scenario (solar when present),
        # so the delta is the battery's INCREMENTAL contribution. Measuring from
        # baseline would fold solar's own peak reduction into a battery-only
        # ceiling and trip this check spuriously.
        ref = scens[scens.index(bess) - 1]
        saved = ref.totals["ircr_aud"] - bess.totals["ircr_aud"]
        theo = (bess_kw_y / 1000.0) * bess.ircr.get("effective_per_mw_yr", 0.0)
        if saved > theo * 1.01:
            bess.problems.append(
                f"IRCR saving ${saved:,.0f} exceeds theoretical max ${theo:,.0f}")

    sel_fy = int(args.price_year) if args.price_year else int(fy_end_series(idx).max())
    meta = {
        "generated_at": pd.Timestamp.now(tz="Australia/Perth").isoformat(timespec="seconds"),
        "git_commit": _git(["rev-parse", "HEAD"]),
        "git_dirty_src": _git(["status", "--porcelain", "--", "src/"]),
        "load_file": str(args.load),
        "load_column": args.load_column,
        "load_sha256": hashlib.sha256(args.load.read_bytes()).hexdigest()[:16],
        "intervals": len(idx),
        "period_start": str(idx.min()), "period_end": str(idx.max()),
        "annual_site_load_kwh": site_load_kwh,
        "peak_site_load_kw": float(load.max()) * 2.0,
        "min_site_load_kw": float(load.min()) * 2.0,
        "apartment_uplift_pct": args.apartment_uplift_pct,
        "load_components_kwh": components,
        "price_year_fy_end": args.price_year,
        "fy_ends_in_window": [int(f) for f in sorted(fy_end_series(idx).unique())],
        "retail_mode": args.retail_mode,
        "retail_windows": (
            [{"name": "flat", "start": "00:00", "end": "24:00", "days": "all",
              "rate_per_mwh": resolve_rate(inp.energy_pricing.flat_rate_fy, sel_fy)}]
            if inp.energy_pricing.mode == "flat" else
            [{"name": w.name, "start": w.start_hhmm, "end": w.end_hhmm,
              "days": w.days_of_week,
              "rate_per_mwh": resolve_rate(w.rate_fy, sel_fy)}
             for w in inp.energy_pricing.tou_windows]
        ),
        "ess_per_mwh": resolve_rate(inp.ess.rate_per_mwh_fy, sel_fy),
        "market_fees_per_mwh": resolve_rate(inp.market_fees.rate_per_mwh_fy, sel_fy),
        "greenpower": args.greenpower,
        "solar": {
            "dc_kw": args.solar_dc_kw, "inverter_kw": args.solar_inverter_kw,
            "azimuth_requested": args.azimuth, "azimuth_used": az_used,
            "soiling_derate": args.soiling_derate,
            "profile_kwh_per_kwp": yield_per_kwp,
            "annual_ac_kwh": float(solar_ac.sum()),
            "annual_ac_kwh_per_kwp": (float(solar_ac.sum()) / args.solar_dc_kw
                                      if args.solar_dc_kw else 0.0),
            "peak_ac_kw": float(solar_ac.max()) * 2.0,
            "clipping_pct": 100.0 * max(0.0, 1.0 - (
                float(solar_ac.sum()) / (yield_per_kwp * args.solar_dc_kw
                                         * args.soiling_derate * 0.98)))
            if yield_per_kwp else 0.0,
        },
        "bess": {"energy_kwh": bess_kwh_y, "power_kw": bess_kw_y,
                 "nameplate_energy_kwh": args.bess_kwh,
                 "nameplate_power_kw": args.bess_kw,
                 "c_rate": bess_kw_y / bess_kwh_y if bess_kwh_y else 0.0,
                 "rte_round_trip": 0.92, "soc_min": 0.10, "soc_max": 0.90,
                 "usable_kwh": bess_kwh_y * 0.8,
                 "allow_grid_charge": args.grid_charge},
        "projection": {
            "year": yr,
            "escalation_pct": args.escalation_pct,
            "escalation_factor": (1.0 + args.escalation_pct / 100.0) ** (yr - 1),
            "solar_degradation_pct_per_year": args.solar_degradation_pct,
            "solar_output_factor": (1.0 - args.solar_degradation_pct / 100.0) ** (yr - 1),
            "bess_degradation_pct_per_year": args.bess_degradation_pct,
            "bess_capacity_factor": bess_deg,
        },
        "site": {"tni": args.tni, "voltage": args.voltage, "power_factor": args.power_factor,
                 "dlf": scens[0].totals and None},
        "warnings": warnings,
        "runtime_s": round(time.perf_counter() - t0, 2),
    }
    meta["site"]["dlf"] = float(_series_per_interval_fy(inp.losses.dlf_fy, idx).iloc[0])
    meta["site"]["tlf"] = float(_series_per_interval_fy(inp.losses.tlf_fy, idx).iloc[0])

    payload = {
        "meta": meta,
        "scenarios": {
            s.name: {
                "label": s.label, "tariff": s.tariff,
                "tariff_margin_pct": s.tariff_margin_pct,
                "tariff_ladder": s.tariff_ladder,
                "lines": [asdict(x) for x in s.lines],
                "totals": s.totals, "memo": s.memo,
                "network_by_fy": s.network_by_fy,
                "ircr": {k: (str(v) if k == "cap_year" else v) for k, v in s.ircr.items()},
                "problems": s.problems,
            } for s in scens
        },
    }
    args.out.parent.mkdir(parents=True, exist_ok=True)
    args.out.write_text(json.dumps(payload, indent=1, default=str), encoding="utf-8")

    if args.json_only:
        print(str(args.out))
        return 0

    # Buffer the report and print it last: HiGHS logs at the C level, so its
    # output cannot be captured and would otherwise interleave with the tables.
    buf = []
    for w in warnings:
        buf.append(f"\n  !! WARNING: {w}")
    for s in scens:
        buf.append(render_buildup(s, site_load_kwh))
        buf.append("\n  MEMO")
        buf.append(render_memo(s))
        if s.tariff_margin_pct is not None and s.tariff_margin_pct < 1.0:
            buf.append(f"\n  !! WARNING: tariff margin {s.tariff_margin_pct:.3f}% "
                       f"- {s.tariff} is not meaningfully cheaper than the runner-up")
        buf.append("\n  ELIGIBLE TARIFFS (network cost/yr on this scenario's import)")
        buf.append(render_tariff_ladder(s))
        buf.append("\n  IRCR PEAK INTERVALS (top 12, Dec-Mar weekdays 17:00-19:00)")
        buf.append(render_ircr_peaks(s))
        buf.append("\n  MONTHLY BILLED DEMAND")
        buf.append(render_monthly_demand(s))
        for p in s.problems:
            buf.append(f"  !! INVARIANT: {p}")
    buf.append(render_comparison(scens, site_load_kwh))
    buf.append(f"\n  wrote {args.out}")
    print("\n".join(buf))
    return 1 if any(s.problems for s in scens) else 0


if __name__ == "__main__":
    raise SystemExit(main())
