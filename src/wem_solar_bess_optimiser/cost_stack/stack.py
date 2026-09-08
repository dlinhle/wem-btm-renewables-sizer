"""Cost-stack orchestrator. SPEC §5."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional

import numpy as np
import pandas as pd

from ..domain.types import (
    CostStackInputs,
    SiteStandingData,
    TOUWindowSeries,
)
from ..utils.intervals import (
    cap_year_end_for,
    cap_year_end_series,
    cy_for,
    cy_series,
    fy_end_for,
    fy_end_series,
    resolve_rate,
)
from . import network as network_mod


@dataclass
class CostStackResult:
    total_aud: float
    energy_aud: float
    export_revenue_aud: float
    lgc_aud: float
    stc_aud: float
    ess_aud: float
    market_fees_aud: float
    renewable_product_aud: float
    losses_uplift_aud: float
    ircr_aud: float
    network_aud: float
    per_interval: pd.DataFrame  # 30-min, $ columns per component
    fy_breakdown: pd.DataFrame  # annual totals by FY end
    cy_breakdown: pd.DataFrame
    cap_year_breakdown: pd.DataFrame
    methodology: dict = field(default_factory=dict)


# ---- Helpers ---------------------------------------------------------------


def _matches_window(idx: pd.DatetimeIndex, w: TOUWindowSeries) -> np.ndarray:
    sh, sm = (int(x) for x in w.start_hhmm.split(":"))
    eh, em = (int(x) for x in w.end_hhmm.split(":"))
    start = sh * 60 + sm
    end = eh * 60 + em if not (eh == 24 and em == 0) else 24 * 60
    minutes_of_day = idx.hour.values * 60 + idx.minute.values
    if start <= end:
        in_time = (minutes_of_day >= start) & (minutes_of_day < end)
    else:
        in_time = (minutes_of_day >= start) | (minutes_of_day < end)
    dow = idx.dayofweek.values
    if w.days_of_week == "weekdays":
        in_dow = dow < 5
    elif w.days_of_week == "weekends":
        in_dow = dow >= 5
    else:
        in_dow = np.ones(len(idx), dtype=bool)
    return in_time & in_dow


def _series_per_interval_fy(
    rate_per_mwh_series, idx: pd.DatetimeIndex
) -> pd.Series:
    """Resolve an FY rate series at each interval, returning $/MWh."""
    fy = fy_end_series(idx)
    unique = sorted(fy.unique())
    rate_by_fy = {int(f): resolve_rate(rate_per_mwh_series, int(f)) for f in unique}
    return pd.Series(fy.map(rate_by_fy).values, index=idx, dtype=float)


def _energy_rate_per_interval(
    inp: CostStackInputs, idx: pd.DatetimeIndex
) -> pd.Series:
    """Return $/MWh for energy at each interval, by TOU window or flat."""
    if inp.energy_pricing.mode == "flat":
        return _series_per_interval_fy(inp.energy_pricing.flat_rate_fy, idx)
    # TOU: walk windows in order; first match wins. SPEC §5.2 — "off-peak" catch-all
    # must come last (it's days_of_week=all). We honour the YAML's order.
    rate = pd.Series(np.nan, index=idx, dtype=float)
    fy = fy_end_series(idx)
    unique_fy = sorted(fy.unique())
    for w in inp.energy_pricing.tou_windows:
        mask = _matches_window(idx, w)
        # Resolve once per FY for this window.
        rate_by_fy = {int(f): resolve_rate(w.rate_fy, int(f)) for f in unique_fy}
        candidate = pd.Series(fy.map(rate_by_fy).values, index=idx, dtype=float)
        # Only fill where NaN (earlier windows win).
        rate = rate.where(~(rate.isna() & mask), candidate)
    if rate.isna().any():
        raise ValueError(
            "Energy TOU windows do not cover all intervals; "
            "add a catch-all window with days_of_week='all'."
        )
    return rate


# ---- Cost components -------------------------------------------------------


def energy_cost_series(
    import_kwh: pd.Series, inp: CostStackInputs
) -> pd.Series:
    """SPEC §5.2."""
    rate = _energy_rate_per_interval(inp, import_kwh.index)
    return import_kwh * rate / 1000.0  # $/MWh × kWh / 1000


def export_revenue_series(
    export_kwh: pd.Series, inp: CostStackInputs
) -> pd.Series:
    """SPEC §5.2A — revenue (positive)."""
    rate = _series_per_interval_fy(inp.export_pricing.feed_in_per_mwh_fy, export_kwh.index)
    return export_kwh * rate / 1000.0


def lgc_cost_series(import_kwh: pd.Series, inp: CostStackInputs) -> pd.Series:
    """SPEC §5.3."""
    idx = import_kwh.index
    cy = cy_series(idx)
    unique = sorted(cy.unique())
    rpp = {int(c): resolve_rate(inp.lgc.rpp_pct_cy, int(c)) for c in unique}
    spot = {int(c): resolve_rate(inp.lgc.spot_price_cy, int(c)) for c in unique}
    rate_per_mwh = pd.Series(
        [rpp[int(c)] / 100.0 * spot[int(c)] for c in cy.values],
        index=idx,
        dtype=float,
    )
    return import_kwh * rate_per_mwh / 1000.0


def stc_cost_series(import_kwh: pd.Series, inp: CostStackInputs) -> pd.Series:
    """SPEC §5.3 — STC, with phaseout."""
    idx = import_kwh.index
    cy = cy_series(idx)
    out_arr = np.zeros(len(idx), dtype=float)
    kwh_arr = import_kwh.to_numpy(copy=False)
    for c in sorted(cy.unique()):
        c_int = int(c)
        mask = cy.values == c
        if c_int >= inp.stc.phaseout_year:
            continue
        stp = resolve_rate(inp.stc.stp_pct_cy, c_int)
        spot = resolve_rate(inp.stc.spot_price_cy, c_int)
        rate_per_mwh = stp / 100.0 * spot
        out_arr[mask] = kwh_arr[mask] * rate_per_mwh / 1000.0
    return pd.Series(out_arr, index=idx, dtype=float)


def ess_cost_series(import_kwh: pd.Series, inp: CostStackInputs) -> pd.Series:
    """SPEC §5.5."""
    rate = _series_per_interval_fy(inp.ess.rate_per_mwh_fy, import_kwh.index)
    return import_kwh * rate / 1000.0


def market_fees_cost_series(import_kwh: pd.Series, inp: CostStackInputs) -> pd.Series:
    rate = _series_per_interval_fy(inp.market_fees.rate_per_mwh_fy, import_kwh.index)
    return import_kwh * rate / 1000.0


def renewable_product_cost_series(import_kwh: pd.Series, inp: CostStackInputs) -> pd.Series:
    if not inp.renewable_product:
        return pd.Series(0.0, index=import_kwh.index, dtype=float)
    rp = inp.renewable_product
    if rp.mode == "premium_all_imports":
        if rp.premium_per_mwh_fy is None:
            return pd.Series(0.0, index=import_kwh.index, dtype=float)
        rate = _series_per_interval_fy(rp.premium_per_mwh_fy, import_kwh.index)
        return import_kwh * rate / 1000.0
    # free_power_window — handled by zeroing the energy component (returned here as 0)
    return pd.Series(0.0, index=import_kwh.index, dtype=float)


def apply_losses(volumetric: pd.Series, inp: CostStackInputs) -> pd.Series:
    """SPEC §5.7 — multiplicative DLF×TLF uplift to volumetric components."""
    if not inp.losses.apply_dlf_tlf_to_volumetric:
        return volumetric.copy()
    dlf = _series_per_interval_fy(inp.losses.dlf_fy, volumetric.index)
    tlf = _series_per_interval_fy(inp.losses.tlf_fy, volumetric.index)
    return volumetric * dlf * tlf


# ---- IRCR (published peaks when supplied; window proxy otherwise) ---------


def ircr_actual_12_peak_per_interval_cost(
    import_kwh: pd.Series, inp: CostStackInputs
) -> tuple[pd.Series, dict]:
    """IRCR costed on the published SWIS peak trading intervals. SPEC §5.4.2.

    Mode A. A customer's Individual Reserve Capacity Requirement is set by its
    demand *during the intervals the system peaked*, not during its own busiest
    half hours, so the two can differ sharply: a site whose own peak misses the
    system peak carries less capacity than the window proxy implies, and one
    that coincides with it carries more. The proxy also screens to weekdays,
    which the real peaks need not respect.

    Peaks are supplied per cap-year through ``ircr.user_supplied_future_peaks``
    as timestamps matching the load index — interval-start, tz-naive local, the
    convention the meter data uses. A supplied timestamp absent from the index
    is reported in the methodology rather than silently skipped, because a peak
    that fails to match is a data-alignment error, not a zero-demand interval.
    """
    methodology: dict = {"mode": "actual_12_peak", "by_cap_year": {}}
    out = pd.Series(0.0, index=import_kwh.index, dtype=float)
    idx = import_kwh.index
    for cap_year, stamps in (inp.ircr.user_supplied_future_peaks or {}).items():
        c_int = int(cap_year)
        wanted = [pd.Timestamp(s) for s in stamps]
        present = [t for t in wanted if t in idx]
        missing = [str(t) for t in wanted if t not in idx]
        if not present:
            methodology["by_cap_year"][c_int] = {
                "n_intervals": 0, "missing_intervals": missing,
                "note": "no supplied peak interval falls inside the load window",
            }
            continue
        peak_mw = np.array([float(import_kwh.loc[t]) * 2.0 / 1000.0 for t in present])
        median_mw = float(np.median(peak_mw))
        tdl = resolve_rate(inp.ircr.tdl_ratio_cap, c_int)
        total = resolve_rate(inp.ircr.total_ratio_cap, c_int)
        rcp = resolve_rate(inp.ircr.rcp_dollars_per_mw_year_cap, c_int)
        srcc = resolve_rate(inp.ircr.srcc_pct_cap, c_int)
        capacity_mw = median_mw * tdl * total * (1 + srcc / 100.0)
        annual_cost = capacity_mw * rcp
        # Spread the annual charge across the contributing intervals, as the
        # window proxy does, so the per-interval frame stays comparable and the
        # dispatcher's price signal keeps the same shape.
        for ts in present:
            out.loc[ts] += annual_cost / len(present)
        order = np.argsort(-peak_mw)
        methodology["by_cap_year"][c_int] = {
            "median_mw": median_mw,
            "tdl": tdl,
            "total": total,
            "srcc_pct": srcc,
            "rcp": rcp,
            "capacity_mw": capacity_mw,
            "annual_cost_aud": annual_cost,
            "n_intervals": len(present),
            "peak_timestamps": [str(present[i]) for i in order],
            "peak_mw": [float(peak_mw[i]) for i in order],
            "missing_intervals": missing,
        }
    return out, methodology


def ircr_window_proxy_per_interval_cost(
    import_kwh: pd.Series, inp: CostStackInputs
) -> tuple[pd.Series, dict]:
    """Compute IRCR cost per interval using Mode B (window proxy).

    SPEC §5.4.3. This is the fallback that doesn't require fetching the AEMO CSV.
    Returns (per-interval $ Series, methodology dict).
    """
    methodology: dict = {"mode": "window_proxy", "by_cap_year": {}}
    out = pd.Series(0.0, index=import_kwh.index, dtype=float)
    cap_year = cap_year_end_series(import_kwh.index)
    cy_values = cap_year.unique()
    # Window defaults: 17:00 – 19:00 (typical AEMO Hot Season peaks).
    start_hhmm = inp.ircr.window_proxy_override_start_hour or "17:00"
    end_hhmm = inp.ircr.window_proxy_override_end_hour or "19:00"
    start_minutes = int(start_hhmm.split(":")[0]) * 60 + int(start_hhmm.split(":")[1])
    end_minutes = int(end_hhmm.split(":")[0]) * 60 + int(end_hhmm.split(":")[1])
    idx = import_kwh.index
    minutes_of_day = idx.hour.values * 60 + idx.minute.values
    in_window = (minutes_of_day >= start_minutes) & (minutes_of_day < end_minutes)
    dow = idx.dayofweek.values
    is_weekday = dow < 5
    is_hot_season = (idx.month.values == 12) | (idx.month.values <= 3)
    # 1 Apr is excluded: the Hot Season is 1 Dec – 1 Apr; we treat April as outside.
    eligible = in_window & is_weekday & is_hot_season
    for c in cy_values:
        c_int = int(c)
        # Mask intervals belonging to this cap-year AND inside the eligible window.
        cap_mask = (cap_year.values == c) & eligible
        if not cap_mask.any():
            continue
        candidate_kwh = import_kwh.values[cap_mask]
        candidate_idx = idx[cap_mask]
        n = min(inp.ircr.window_proxy_top_n, len(candidate_kwh))
        if n == 0:
            continue
        top_pos = np.argpartition(candidate_kwh, -n)[-n:]
        top_kwh = candidate_kwh[top_pos]
        top_ts = candidate_idx[top_pos]
        # Median MW = median(kWh × 2 / 1000) — 30-min energy → MW
        top_mw = top_kwh * 2.0 / 1000.0
        # Sort by MW descending so the breakdown reads top-down.
        order = np.argsort(-top_mw)
        top_ts = top_ts[order]
        top_kwh = top_kwh[order]
        top_mw = top_mw[order]
        median_raw_mw = float(np.median(top_mw))
        # Scale toward the demand actually carried during the system peaks. The
        # proxy ranks the customer's OWN busiest in-window intervals, which need
        # not coincide with the SWIS peak that sets IRCR; where published peak
        # intervals exist they can be used to calibrate this factor.
        factor = float(inp.ircr.window_proxy_median_factor)
        median_mw = median_raw_mw * factor
        tdl = resolve_rate(inp.ircr.tdl_ratio_cap, c_int)
        total = resolve_rate(inp.ircr.total_ratio_cap, c_int)
        rcp = resolve_rate(inp.ircr.rcp_dollars_per_mw_year_cap, c_int)
        srcc = resolve_rate(inp.ircr.srcc_pct_cap, c_int)
        capacity_mw = median_mw * tdl * total * (1 + srcc / 100.0)
        annual_cost = capacity_mw * rcp
        # Allocate the annual cost equally across the n contributing intervals.
        per_interval = annual_cost / n
        for ts in top_ts:
            out.loc[ts] += per_interval
        methodology["by_cap_year"][c_int] = {
            "median_mw": median_mw,
            "median_raw_mw": median_raw_mw,
            "median_factor": factor,
            "tdl": tdl,
            "total": total,
            "srcc_pct": srcc,
            "rcp": rcp,
            "capacity_mw": float(capacity_mw),
            "annual_cost_aud": annual_cost,
            "n_intervals": n,
            "peak_timestamps": [str(t) for t in top_ts],
            "peak_intervals": [
                {"ts": str(ts), "kwh": float(kwh), "mw": float(mw)}
                for ts, kwh, mw in zip(top_ts, top_kwh, top_mw)
            ],
            "window": f"{start_hhmm}-{end_hhmm}",
        }
    return out, methodology


# ---- Orchestrator ----------------------------------------------------------


def compute_cost_stack(
    import_kwh_30min: pd.Series,
    standing_data: SiteStandingData,
    cost_inputs: CostStackInputs,
    tariff: str,
    export_kwh_30min: Optional[pd.Series] = None,
    include_network: bool = True,
) -> CostStackResult:
    """Compute the full cost stack for one project window of 30-min data.

    SPEC §5.8.
    """
    import_kwh = import_kwh_30min.astype(float)
    if export_kwh_30min is None:
        export_kwh = pd.Series(0.0, index=import_kwh.index, dtype=float)
    else:
        export_kwh = export_kwh_30min.reindex(import_kwh.index, fill_value=0.0).astype(float)

    # Volumetric components — pre-loss.
    energy = energy_cost_series(import_kwh, cost_inputs)
    lgc = lgc_cost_series(import_kwh, cost_inputs)
    stc = stc_cost_series(import_kwh, cost_inputs)
    ess = ess_cost_series(import_kwh, cost_inputs)
    mkt = market_fees_cost_series(import_kwh, cost_inputs)
    rp = renewable_product_cost_series(import_kwh, cost_inputs)

    # Free-power windows zero the energy component (§5.6).
    if (
        cost_inputs.renewable_product
        and cost_inputs.renewable_product.mode == "free_power_window"
        and cost_inputs.renewable_product.free_windows
    ):
        mask = np.zeros(len(import_kwh.index), dtype=bool)
        for w in cost_inputs.renewable_product.free_windows:
            mask |= _matches_window(import_kwh.index, w)
        energy = energy.where(~pd.Series(mask, index=import_kwh.index), 0.0)

    # Apply DLF×TLF uplift to volumetric components.
    pre_loss_volumetric = energy + lgc + stc + ess + mkt + rp
    post_loss_volumetric = apply_losses(pre_loss_volumetric, cost_inputs)
    losses_uplift = (post_loss_volumetric - pre_loss_volumetric).sum()

    # Re-split the loss uplift proportionally for the per-component breakdown.
    if cost_inputs.losses.apply_dlf_tlf_to_volumetric:
        dlf = _series_per_interval_fy(cost_inputs.losses.dlf_fy, import_kwh.index)
        tlf = _series_per_interval_fy(cost_inputs.losses.tlf_fy, import_kwh.index)
        mult = dlf * tlf
        energy_u = energy * mult
        lgc_u = lgc * mult
        stc_u = stc * mult
        ess_u = ess * mult
        mkt_u = mkt * mult
        rp_u = rp * mult
    else:
        energy_u, lgc_u, stc_u, ess_u, mkt_u, rp_u = energy, lgc, stc, ess, mkt, rp

    # IRCR — Mode A on the published SWIS peaks where they have been supplied,
    # Mode B window proxy otherwise. There is still no AEMO CSV fetch, so
    # ``mode: actual_12_peak`` alone is not enough to select Mode A.
    if cost_inputs.ircr.mode == "actual_12_peak" and cost_inputs.ircr.user_supplied_future_peaks:
        ircr_series, ircr_meth = ircr_actual_12_peak_per_interval_cost(import_kwh, cost_inputs)
    else:
        ircr_series, ircr_meth = ircr_window_proxy_per_interval_cost(import_kwh, cost_inputs)

    # Export revenue (positive — subtracted from total).
    export_rev = export_revenue_series(export_kwh, cost_inputs)

    # Network — per FY.
    network_total = 0.0
    network_breakdown = []
    if include_network:
        fy = fy_end_series(import_kwh.index)
        df_import = import_kwh.to_frame(name="kWh")
        for f in sorted(fy.unique()):
            fy_int = int(f)
            mask = (fy.values == f)
            sub = df_import.loc[mask]
            try:
                from . import wp_tariff_reference as _wp
                pricing_zone = _wp.pricing_zone_for_tni(standing_data.tni or "WMUR")
                tot, br = network_mod.network_annual_cost(
                    sub, tariff=tariff, fy_end=fy_int,
                    cmd_kVA=standing_data.cmd_kVA,
                    assumed_power_factor=standing_data.assumed_power_factor,
                    pricing_zone=pricing_zone,
                    distance_to_substation_km=standing_data.distance_to_substation_km or 0.0,
                    tni=standing_data.tni,
                )
                network_total += tot
                network_breakdown.append({"fy_end": fy_int, "total_aud": tot})
            except FileNotFoundError:
                # Fall back to escalation from the latest vendored FY. The
                # naive fallback used to apply only `flat_c_per_kwh + fixed`,
                # which collapses for TOU/demand tariffs (RT3/RT5/RT19/RT37…)
                # whose `flat_c_per_kwh is None`. We now apply the full TOU +
                # demand + fixed structure using the escalated rates.
                from .. import ACTIVE_FY_PRICE_LIST
                latest_fy = int(ACTIVE_FY_PRICE_LIST.split("-")[0]) + 1  # "2026-27" -> 2027
                with network_mod.use_price_list_fy(latest_fy):
                    rates = network_mod.get_tariff_rates(tariff)
                rates_esc = network_mod.fallback_escalate_rates(
                    rates, years_beyond=fy_int - latest_fy
                )
                kwh = sub["kWh"]
                days = max(1, (sub.index.max() - sub.index.min()).days + 1)
                fixed_c = (rates_esc.fixed_c_per_day or 0.0) * days
                if rates_esc.flat_c_per_kwh is not None:
                    energy_c = float((kwh * rates_esc.flat_c_per_kwh).sum())
                elif (rates_esc.on_peak_c_per_kwh is not None) or (
                    rates_esc.off_peak_c_per_kwh is not None
                ):
                    on = float(rates_esc.on_peak_c_per_kwh or 0.0)
                    off = float(rates_esc.off_peak_c_per_kwh or 0.0)
                    labels = pd.Series(
                        [network_mod.classify_tou(t) for t in kwh.index],
                        index=kwh.index,
                    )
                    energy_c = float(
                        kwh[labels == "on_peak"].sum() * on
                        + kwh[labels == "off_peak"].sum() * off
                    )
                else:
                    energy_c = 0.0
                demand_c = 0.0
                if rates_esc.demand_c_per_kva_day is not None:
                    kw = kwh * 2.0
                    kva = kw / standing_data.assumed_power_factor
                    monthly = kva.groupby([kva.index.year, kva.index.month])
                    for (_y, _m), grp in monthly:
                        max_kva = float(grp.max())
                        month_days = int(grp.resample("D").size().count())
                        demand_c += (
                            max_kva * rates_esc.demand_c_per_kva_day * month_days
                        )
                tot = (fixed_c + energy_c + demand_c) / 100.0
                network_total += tot
                network_breakdown.append(
                    {"fy_end": fy_int, "total_aud": tot, "fallback": True}
                )

    # Sensitivity scalar: multiply every grid-import cost component by the
    # configured multiplier. Export revenue is NOT scaled — it's a credit
    # against the import bill, not an import cost. Baseline and with-system
    # stacks share the same multiplier so savings stay apples-to-apples.
    gim = float(getattr(cost_inputs, "grid_import_cost_multiplier", 1.0) or 1.0)
    if gim != 1.0:
        energy_u = energy_u * gim
        lgc_u = lgc_u * gim
        stc_u = stc_u * gim
        ess_u = ess_u * gim
        mkt_u = mkt_u * gim
        rp_u = rp_u * gim
        ircr_series = ircr_series * gim
        network_total *= gim
        losses_uplift *= gim
        # Surface the multiplier in the IRCR methodology so the drill-down's
        # annual_cost_aud matches the actual bill (rcp / capacity_mw stay
        # un-scaled because they're explanatory inputs, not output dollars).
        for cy_info in ircr_meth.get("by_cap_year", {}).values():
            cy_info["annual_cost_aud"] = float(cy_info.get("annual_cost_aud", 0.0)) * gim
        ircr_meth["grid_import_cost_multiplier"] = gim

    per_interval = pd.DataFrame(
        {
            "energy_aud": energy_u,
            "lgc_aud": lgc_u,
            "stc_aud": stc_u,
            "ess_aud": ess_u,
            "market_fees_aud": mkt_u,
            "renewable_product_aud": rp_u,
            "ircr_aud": ircr_series,
            "export_revenue_aud": -export_rev,  # negative as it offsets cost
        }
    )
    per_interval["volumetric_total_aud"] = per_interval[
        ["energy_aud", "lgc_aud", "stc_aud", "ess_aud", "market_fees_aud", "renewable_product_aud"]
    ].sum(axis=1)

    energy_total = float(energy_u.sum())
    lgc_total = float(lgc_u.sum())
    stc_total = float(stc_u.sum())
    ess_total = float(ess_u.sum())
    mkt_total = float(mkt_u.sum())
    rp_total = float(rp_u.sum())
    ircr_total = float(ircr_series.sum())
    export_total = float(export_rev.sum())

    total_aud = (
        energy_total + lgc_total + stc_total + ess_total + mkt_total + rp_total
        + ircr_total + network_total - export_total
    )

    # FY/CY/Cap-year breakdowns
    fy_bd = per_interval.assign(fy=fy_end_series(per_interval.index).values).groupby("fy").sum(numeric_only=True)
    cy_bd = per_interval.assign(cy=cy_series(per_interval.index).values).groupby("cy").sum(numeric_only=True)
    cap_bd = per_interval.assign(cap=cap_year_end_series(per_interval.index).values).groupby("cap").sum(numeric_only=True)

    return CostStackResult(
        total_aud=total_aud,
        energy_aud=energy_total,
        export_revenue_aud=export_total,
        lgc_aud=lgc_total,
        stc_aud=stc_total,
        ess_aud=ess_total,
        market_fees_aud=mkt_total,
        renewable_product_aud=rp_total,
        losses_uplift_aud=float(losses_uplift),
        ircr_aud=ircr_total,
        network_aud=network_total,
        per_interval=per_interval,
        fy_breakdown=fy_bd,
        cy_breakdown=cy_bd,
        cap_year_breakdown=cap_bd,
        methodology={"ircr": ircr_meth, "network_per_fy": network_breakdown},
    )
