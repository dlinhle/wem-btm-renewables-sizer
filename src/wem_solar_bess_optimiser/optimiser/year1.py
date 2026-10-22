"""Year-1 evaluation. SPEC §7.3."""
from __future__ import annotations

import time
from dataclasses import dataclass, field

from typing import Literal, Optional

import numpy as np
import pandas as pd

from ..bess.dispatch_lp import dispatch_lp
from ..bess.dispatch_rule import dispatch_rule
from ..cost_stack.stack import compute_cost_stack
from ..cost_stack.tariff_selection import select_cheapest_tariff
from ..utils.intervals import cap_year_end_series, resolve_rate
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
    annual_solar_self_consumption_kwh: float   # direct solar->load only
    annual_solar_export_kwh: float
    annual_bess_throughput_kwh: float
    bess_cycles_year1: float
    monthly_peak_kva_with_system: dict
    dispatch_strategy: str
    runtime_seconds: float
    # Solar that is neither exported nor curtailed -- i.e. everything the site
    # actually absorbed, including energy routed through the battery and
    # discharged against load later. This is the quantity a rooftop licence
    # priced on "renewable absorption into the load" is written against;
    # ``annual_solar_self_consumption_kwh`` excludes battery-routed energy and
    # so understates it. Absorption computed this way is also robust to the LP's
    # export/curtail degeneracy -- the tie-breaker prices `x` but not `curt`, so
    # the split between them is solver-dependent while their sum is not.
    annual_solar_absorbed_kwh: float = 0.0
    annual_solar_curtailed_kwh: float = 0.0
    curtailed_kwh: pd.Series | None = None
    ircr_capacity_mw: float = 0.0  # capacity-adjusted MW used to allocate IRCR
    tariff: str = ""
    baseline_breakdown: dict = field(default_factory=dict)
    with_system_breakdown: dict = field(default_factory=dict)
    ircr_breakdown: dict = field(default_factory=dict)


def _ircr_lp_signal(load_index: pd.DatetimeIndex, ircr_cfg):
    """IRCR peak-shave signal for the LP dispatch.

    Mirrors ``ircr_window_proxy_per_interval_cost``: the IRCR charge is set by
    the median of the top-K grid-import intervals in the Hot-Season (Dec–Mar)
    weekday peak window. Returns ``(eligible_mask, marginal_price_per_kwh,
    top_k)`` where the price is the marginal capacity value of shaving 1 kWh
    off the top-K in-window imports:

        cost      = median(top-K MW) × TDL × Total × (1 + SRCC%) × RCP
        median    ≈ mean(top-K MW) = sum(top-K MW) / K   (peaks shave flat)
        MW        = kWh × 2 / 1000
        ⇒ d(cost)/d(sum top-K kWh) = K_factor × (2/1000) / K

    Rates are resolved at the cap-year covering the most eligible intervals
    (year-1 dispatch spans a single Hot Season, so one cap-year dominates).
    """
    idx = load_index
    start = ircr_cfg.window_proxy_override_start_hour or "17:00"
    end = ircr_cfg.window_proxy_override_end_hour or "19:00"
    sm = int(start.split(":")[0]) * 60 + int(start.split(":")[1])
    em = int(end.split(":")[0]) * 60 + int(end.split(":")[1])
    mod = idx.hour.values * 60 + idx.minute.values
    in_window = (mod >= sm) & (mod < em)
    is_weekday = idx.dayofweek.values < 5
    is_hot = (idx.month.values == 12) | (idx.month.values <= 3)
    eligible = in_window & is_weekday & is_hot
    top_k = int(ircr_cfg.window_proxy_top_n)
    if not eligible.any():
        return eligible, 0.0, top_k
    # Cap-year covering the most eligible intervals sets the rates.
    cap_year = cap_year_end_series(idx).values[eligible]
    vals, counts = np.unique(cap_year, return_counts=True)
    c_int = int(vals[int(np.argmax(counts))])
    tdl = resolve_rate(ircr_cfg.tdl_ratio_cap, c_int)
    total = resolve_rate(ircr_cfg.total_ratio_cap, c_int)
    rcp = resolve_rate(ircr_cfg.rcp_dollars_per_mw_year_cap, c_int)
    srcc = resolve_rate(ircr_cfg.srcc_pct_cap, c_int)
    k_eff = min(top_k, int(eligible.sum()))
    k_factor = (tdl * total * (1.0 + srcc / 100.0) * rcp
                * float(ircr_cfg.window_proxy_median_factor))  # $/MW-year
    lam = k_factor * (2.0 / 1000.0) / k_eff if k_eff > 0 else 0.0
    return eligible, float(lam), top_k


def _tou_labels(index: pd.DatetimeIndex, tariff: str) -> np.ndarray:
    """Band label per interval, as ``network.classify_tou`` gives it, in one pass."""
    from ..cost_stack import wp_tariff_reference as wp
    wd, we = wp.WEEKDAY_TOU.get(tariff), wp.WEEKEND_TOU.get(tariff)
    if wd is None or we is None:
        raise KeyError(f"no TOU table for tariff {tariff!r}")
    hours = index.hour.to_numpy()
    weekend = index.dayofweek.to_numpy() >= 5
    return np.where(weekend, np.asarray(we, dtype=object)[hours],
                    np.asarray(wd, dtype=object)[hours])


def network_lp_signal(index: pd.DatetimeIndex, tariff: str, fy_end: int | None, pf: float,
                      baseline_load: pd.Series | None = None,
                      cmd_kva: float | None = None):
    """The network tariff as the LP sees it: a time-of-use energy rate per
    interval ($/kWh) and, for a demand-billed tariff, the demand periods and
    the dollar value of one more kWh-per-half-hour on each period's maximum.

    With ``fy_end`` given, one price list prices the whole window (as the tenant
    study bills it). With ``fy_end=None`` each interval takes its own financial
    year's list, as the cost stack does; a year with no vendored list takes
    the latest one escalated at 2.5 %/yr, the cost stack's fallback rate.

    Monthly bases are billed on a days-weighted mean of the monthly maxima, so
    a month's maximum costs rate x days-in-month. The annual basis (RT5/RT6) is
    billed per financial year, linear above the tier's lower threshold; the
    tier and its off-peak discount are fixed at the baseline load's values,
    which is exact as long as the battery does not move the site across a
    tier. RT7/RT8 with a contract maximum demand bill the contract figure, so
    the battery cannot move the charge and there is no demand term.
    """
    from .. import ACTIVE_FY_PRICE_LIST
    from ..cost_stack import network as nm
    from ..cost_stack import wp_tariff_reference as wp
    from ..utils.intervals import fy_end_series

    latest = int(ACTIVE_FY_PRICE_LIST.split("-")[0]) + 1
    n = len(index)
    if fy_end is not None:
        fys = np.full(n, int(fy_end))
    else:
        fys = fy_end_series(index).to_numpy().astype(int)
    labels = _tou_labels(index, tariff)
    basis = wp.demand_basis_for(tariff)
    per_kwh = 2.0 / (pf if wp.demand_unit_for(tariff) == "kVA" else 1.0)
    if tariff in {"RT7", "RT8"} and cmd_kva is not None:
        basis = "none"
    months = index.year.to_numpy() * 100 + index.month.to_numpy()

    energy_c = np.zeros(n)
    groups = np.full(n, -1, dtype=int)
    costs: list[float] = []
    for fy in sorted(set(fys.tolist())):
        seg = fys == fy
        try:
            with nm.use_price_list_fy(fy):
                rates = nm.get_tariff_rates(tariff)
                tiers = nm.get_tariff_tiers(tariff)
            scale = 1.0
        except FileNotFoundError:
            with nm.use_price_list_fy(latest):
                rates = nm.get_tariff_rates(tariff)
                tiers = nm.get_tariff_tiers(tariff)
            scale = 1.025 ** (fy - latest)
        if rates.flat_c_per_kwh is not None:
            energy_c[seg] = float(rates.flat_c_per_kwh) * scale
        else:
            band_rate = {
                "on_peak": rates.on_peak_c_per_kwh or 0.0,
                "shoulder": rates.shoulder_c_per_kwh or 0.0,
                "off_peak": rates.off_peak_c_per_kwh or 0.0,
                "overnight": nm._rate_override(tariff, "overnight_c_per_kwh", rates, default=0.0),
                "super_off_peak": nm._rate_override(tariff, "super_off_peak_c_per_kwh", rates, default=0.0),
            }
            band_rate["anytime"] = band_rate["on_peak"] or band_rate["off_peak"]
            for band, rate in band_rate.items():
                energy_c[seg & (labels == band)] = float(rate) * scale

        if basis == "none" or not tiers or not any(t.demand_c_per_kva_day for t in tiers):
            continue
        if basis in ("monthly_max", "monthly_on_peak_max"):
            billed = seg if basis == "monthly_max" else seg & (labels == "on_peak")
            rate = (tiers[0].demand_c_per_kva_day or 0.0) / 100.0 * scale
            for m in sorted(set(months[seg].tolist())):
                in_month = months == m
                pos = billed & in_month
                if not pos.any():
                    continue
                groups[pos] = len(costs)
                costs.append(rate * (int(in_month.sum()) / 48.0) * per_kwh)
        elif basis == "annual_max":
            base = baseline_load[seg] if baseline_load is not None else None
            peak = float(base.max()) * per_kwh if base is not None and len(base) else 0.0
            tier = nm.pick_demand_tier(tiers, peak)
            share = 0.0
            if tariff in {"RT5", "RT6"} and base is not None:
                off = base[labels[seg] == "off_peak"].sum()
                share = wp.rt5_rt6_discount_share(peak, float(off / max(base.sum(), 1e-9)))
            groups[seg] = len(costs)
            costs.append((tier.demand_c_per_kva_day or 0.0) / 100.0 * scale
                         * (int(seg.sum()) / 48.0) * per_kwh * (1.0 - share))
    return pd.Series(energy_c / 100.0, index=index), groups, np.asarray(costs, dtype=float)


def evaluate_year1(
    solar: SolarConfig,
    bess: BESSConfig,
    year1_load: pd.Series,
    year1_solar_profile: pd.Series,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    tariff: str,
    dispatch: Literal["rule", "lp"] = "lp",
    config_id: str = "cfg",
    pf: float = 0.9,
    auto_pick_scenario_tariff: bool = False,
    tariff_selection_kwargs: Optional[dict] = None,
    network_aware: bool = False,
    network_fy_end: Optional[int] = None,
) -> Year1Result:
    """Evaluate a sized (solar, BESS) configuration over year 1.

    ``tariff`` is the **baseline** tariff — used to cost the raw, no-system
    load and to derive the per-interval marginal price the dispatcher sees.
    It's typically the cheapest eligible non-residential tariff for the raw
    load (set once per project up front).

    ``auto_pick_scenario_tariff`` toggles per-cell tariff re-selection. When
    True, after the BESS dispatch finishes we call
    :func:`~wem_solar_bess_optimiser.cost_stack.tariff_selection.select_cheapest_tariff`
    on the **residual** ``grid_import_kwh`` series and use the winner to
    price the with-system cost stack. This captures the tariff-switch
    benefit that often shows up when a system flattens kVA enough to flip
    the customer off a demand tariff onto a flat tariff (or vice versa).

    The dispatcher itself is **not** re-run under the new tariff — the
    price signal it consumed (volumetric_total_aud / load) has roughly the
    same TOU shape across tariffs, so the dispatch decisions are robust.
    Only the post-dispatch costing changes.

    ``tariff_selection_kwargs`` carries the eligibility envelope to the
    re-selector so it matches the project-level pick:
    ``exclude_demand_tariffs``, ``include_rt5_rt6``, ``fy_end``. If the
    re-selector fails or finds no eligible tariff, we fall back to the
    input ``tariff`` (degrading gracefully to the locked-tariff model).

    Side-effect on the returned ``Year1Result``: ``tariff`` reflects the
    **scenario** tariff actually used to price the with-system side
    (which equals the baseline tariff when auto-pick is off, or for cells
    whose residual selects the same tariff).
    """
    t0 = time.perf_counter()
    # Solar AC, year 1 (no degradation)
    solar_ac = year_ac_output(year1_solar_profile, solar, year_index=0)
    solar_ac = solar_ac.reindex(year1_load.index, fill_value=0.0)
    # Baseline (no solar, no BESS) — costed under the project-level baseline
    # tariff. This is the no-system reference we measure savings against.
    baseline = compute_cost_stack(year1_load, site, cost_inputs, tariff=tariff)
    # Marginal price proxy for the dispatcher (per kWh) — use the per-interval volumetric
    # cost from the baseline; this is roughly what a smart battery would see.
    volumetric = baseline.per_interval["volumetric_total_aud"].div(year1_load.replace(0, 1e-9))
    gim = float(getattr(cost_inputs, "grid_import_cost_multiplier", 1.0) or 1.0)
    ircr_elig = ircr_lam = ircr_k = None
    if dispatch != "rule":
        ircr_elig, ircr_lam, ircr_k = _ircr_lp_signal(year1_load.index, cost_inputs.ircr)

    def _dispatch(signal_tariff: str):
        # ``network_aware`` adds the network tariff the battery actually saves
        # on: its time-of-use energy rate in every interval and, for the LP, its
        # demand charge, priced as the cost stack prices it (each interval's own
        # FY list) unless ``network_fy_end`` pins one list, and scaled by the
        # same sensitivity multiplier as the rest of the bill. The sweep turns
        # it on for the LP.
        price_per_kwh = volumetric
        demand_groups = demand_cost = None
        if network_aware:
            net_energy, demand_groups, demand_cost = network_lp_signal(
                year1_load.index, signal_tariff, network_fy_end, site.assumed_power_factor or pf,
                baseline_load=year1_load, cmd_kva=site.cmd_kVA)
            price_per_kwh = price_per_kwh + net_energy * gim
            demand_cost = demand_cost * gim
        if dispatch == "rule":
            # Pass IRCR window info so the rule dispatch can reserve SoC for
            # the Hot Season weekday peak window (most valuable single
            # discharge of the year — capped median MW drives IRCR cost).
            ircr_cfg = cost_inputs.ircr
            return dispatch_rule(
                year1_load, solar_ac, bess,
                marginal_price_per_kwh=price_per_kwh,
                ircr_window_start_hhmm=ircr_cfg.window_proxy_override_start_hour or "17:00",
                ircr_window_end_hhmm=ircr_cfg.window_proxy_override_end_hour or "19:00",
            )
        # Give the LP the same IRCR incentive the rule dispatch has: penalise
        # the sum of the top-K in-window peak imports at the marginal capacity
        # value, so the battery discharges to shave the IRCR-setting peaks.
        return dispatch_lp(
            year1_load, solar_ac, bess,
            marginal_price_per_kwh=price_per_kwh,
            ircr_price_per_kwh=ircr_lam,
            ircr_eligible=ircr_elig,
            ircr_top_k=ircr_k,
            demand_groups=demand_groups,
            demand_cost_per_kwh=demand_cost,
        )

    def _pick_tariff(dres) -> str:
        # Pick the scenario tariff. With per-cell selection on we re-cost the
        # residual import series under whichever eligible tariff prices it
        # cheapest — the customer would switch onto that tariff post-install.
        if not (auto_pick_scenario_tariff and float(dres.grid_import_kwh.sum()) > 1.0):
            return tariff
        ts_kwargs = dict(tariff_selection_kwargs or {})
        fy_end = ts_kwargs.pop("fy_end", None)
        if fy_end is None:
            fy_end = int(pd.Timestamp(year1_load.index[-1]).year)
        try:
            sel = select_cheapest_tariff(
                dres.grid_import_kwh, site, fy_end=fy_end, **ts_kwargs,
            )
            return sel.chosen or tariff
        except Exception:  # noqa: BLE001
            # Re-selection failed (e.g. price list missing for fy_end) —
            # fall back to the baseline tariff and proceed.
            return tariff

    def _with_system(dres, scenario: str):
        return compute_cost_stack(
            dres.grid_import_kwh, site, cost_inputs, tariff=scenario,
            export_kwh_30min=dres.grid_export_kwh,
        )

    # The dispatcher runs under the baseline tariff's price signal, then the
    # residual is costed under the scenario tariff (= baseline tariff when
    # auto-pick is off or no eligible alternative beat it). Without the network
    # tariff in the signal the TOU shape across tariffs is close enough that
    # the dispatch decisions are stable. With it, the dispatch is tuned to one
    # tariff's bands and demand basis, so when the residual switches tariff we
    # dispatch again under the new one and keep the cheaper of the two.
    d = _dispatch(tariff)
    scenario_tariff = _pick_tariff(d)
    with_sys = _with_system(d, scenario_tariff)
    if network_aware and scenario_tariff != tariff:
        d2 = _dispatch(scenario_tariff)
        t2 = _pick_tariff(d2)
        w2 = _with_system(d2, t2)
        if w2.total_aud < with_sys.total_aud:
            d, scenario_tariff, with_sys = d2, t2, w2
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
        annual_solar_absorbed_kwh=float(
            (solar_ac - d.grid_export_kwh - d.curtailed_or_zero).clip(lower=0.0).sum()
        ),
        annual_solar_curtailed_kwh=float(d.curtailed_or_zero.sum()),
        curtailed_kwh=d.curtailed_or_zero,
        annual_bess_throughput_kwh=throughput,
        bess_cycles_year1=cycles,
        monthly_peak_kva_with_system=monthly_kva,
        dispatch_strategy=dispatch,
        runtime_seconds=time.perf_counter() - t0,
        ircr_capacity_mw=ircr_mw,
        tariff=scenario_tariff,
        baseline_breakdown=baseline_breakdown,
        with_system_breakdown=with_system_breakdown,
        ircr_breakdown=ircr_meth,
    )
