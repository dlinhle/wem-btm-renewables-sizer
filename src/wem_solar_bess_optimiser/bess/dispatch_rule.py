"""Rule-based BESS dispatch. SPEC §6.3."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..domain.types import BESSConfig
from .model import DispatchResult, apply_coupling_topology, soc_bounds


def _parse_hhmm(s: str) -> int:
    h, m = s.split(":")
    return int(h) * 60 + int(m)


def _ircr_remaining_today(
    idx: pd.DatetimeIndex,
    start_hhmm: str,
    end_hhmm: str,
    hot_season_months: tuple[int, ...],
) -> tuple[np.ndarray, np.ndarray]:
    """Return (in_ircr_window per interval, count-of-remaining-IRCR-intervals-today).

    "Remaining today" includes the current interval if it is in-window —
    so during the window the count decreases each step (4 → 3 → 2 → 1 → 0
    on a 17:00-19:00 weekday Hot Season day with 30-min slots), and
    outside the window it stays flat at the day's pending total.
    """
    start_minutes = _parse_hhmm(start_hhmm)
    end_minutes = _parse_hhmm(end_hhmm) if end_hhmm != "24:00" else 24 * 60
    mins_of_day = idx.hour.values * 60 + idx.minute.values
    in_time = (mins_of_day >= start_minutes) & (mins_of_day < end_minutes)
    is_weekday = idx.dayofweek.values < 5
    hot = np.isin(idx.month.values, hot_season_months)
    in_window = in_time & is_weekday & hot

    # Forward-looking count per day: total IRCR intervals on this day minus
    # those already passed *before* the current one. The current interval
    # (if in-window) is counted as remaining — discharge during the window
    # eats from this reserve, which is exactly what we want.
    day_keys = idx.normalize().values
    df = pd.DataFrame({"e": in_window.astype(np.int64), "d": day_keys})
    total_today = df.groupby("d")["e"].transform("sum").to_numpy()
    passed_before = (df.groupby("d")["e"].cumsum() - df["e"]).to_numpy()
    remaining = (total_today - passed_before).astype(np.int64)
    return in_window, remaining


def dispatch_rule(
    load_kwh: pd.Series,
    solar_ac_kwh: pd.Series,
    cfg: BESSConfig,
    marginal_price_per_kwh: pd.Series | None = None,
    ircr_window_start_hhmm: str = "17:00",
    ircr_window_end_hhmm: str = "19:00",
    ircr_hot_season_months: tuple[int, ...] = (12, 1, 2, 3),
) -> DispatchResult:
    """Greedy by-interval dispatch with an **IRCR-aware reserve**.

    Priorities (SPEC §6.3, augmented):
    1. Self-consume solar surplus (charge with surplus, up to limits).
    2. **IRCR-window discharge** — inside the Hot Season weekday IRCR
       window, discharge to load deficit regardless of price quartile.
       IRCR cost = median MW × $/MW × ratios, so a single capped peak in
       this window dominates the IRCR contribution and is the single
       highest-value discharge of the year.
    3. **Reserved out-of-window discharge** — outside the IRCR window, the
       BESS may discharge in top-quartile-priced intervals BUT must leave
       enough SoC to fully discharge p_kwh AC for every remaining IRCR
       interval today. Without this reserve the battery is empty by 17:00
       on Hot Season weekdays and the IRCR median MW isn't shaved.
    4. Avoid grid-charging unless allow_grid_charge AND price is in the cheapest quartile.

    The IRCR window defaults match the cost-stack's window-proxy
    methodology (17:00-19:00 weekdays Dec-Mar). Callers should pass the
    site-specific overrides from ``cost_inputs.ircr``.
    """
    idx = load_kwh.index
    interval_h = 0.5
    soc_min_kwh, soc_max_kwh = soc_bounds(cfg)
    initial = cfg.initial_soc * cfg.energy_kwh
    soc = np.clip(initial, soc_min_kwh, soc_max_kwh)
    eta = cfg.rte_one_way
    p_kwh = cfg.power_kw * interval_h  # max charge/discharge AC kWh per interval

    if marginal_price_per_kwh is None:
        marginal_price_per_kwh = pd.Series(0.1, index=idx)
    mp = marginal_price_per_kwh.reindex(idx, fill_value=0.0).to_numpy()
    # Quartile thresholds
    expensive_threshold = float(np.quantile(mp, 0.75))
    cheap_threshold = float(np.quantile(mp, 0.25))

    in_ircr_window, ircr_remaining_today = _ircr_remaining_today(
        idx, ircr_window_start_hhmm, ircr_window_end_hhmm, ircr_hot_season_months,
    )

    load_arr = load_kwh.to_numpy(copy=False)
    solar_arr = solar_ac_kwh.to_numpy(copy=False)
    n = len(idx)
    charge = np.zeros(n)
    discharge = np.zeros(n)
    soc_series = np.zeros(n)

    # Reserve in DC-side kWh: enough to discharge p_kwh AC for every
    # remaining IRCR-window interval today. To deliver p_kwh AC we need
    # p_kwh / eta DC stored. The reserve for the current interval excludes
    # itself when computing how much we can use outside the window.
    inv_eta = 1.0 / max(eta, 1e-9)

    for i in range(n):
        l = float(load_arr[i])
        s = float(solar_arr[i])
        price = mp[i]
        net_pre = l - s  # >0 = import needed, <0 = surplus
        c = 0.0
        d = 0.0
        if net_pre < 0:
            # Surplus solar — charge BESS first.
            surplus = -net_pre
            headroom_ac = max(0.0, (soc_max_kwh - soc) / max(eta, 1e-9))
            c = min(surplus, p_kwh, headroom_ac)
        else:
            deficit = net_pre
            if in_ircr_window[i]:
                # Top-priority discharge: this IS the IRCR-relevant peak
                # window. No reserve, no price gate.
                available_ac = max(0.0, (soc - soc_min_kwh) * eta)
                d = min(deficit, p_kwh, available_ac)
            elif price >= expensive_threshold:
                # Out-of-window expensive interval — discharge but
                # respect today's IRCR reserve. Each remaining IRCR slot
                # needs (p_kwh / eta) DC; today's reserve is the count of
                # IRCR slots at or after this interval (which is 0 outside
                # Hot Season weekdays or after the window has passed).
                reserve_dc = ircr_remaining_today[i] * (p_kwh * inv_eta)
                usable_dc = max(0.0, soc - soc_min_kwh - reserve_dc)
                available_ac = usable_dc * eta
                d = min(deficit, p_kwh, available_ac)
            # Optional grid-charge during cheapest quartile when load light & solar zero.
            elif cfg.allow_grid_charge and price <= cheap_threshold:
                headroom_ac = max(0.0, (soc_max_kwh - soc) / max(eta, 1e-9))
                c = min(p_kwh, headroom_ac)
        # Update SoC.
        soc = soc + eta * c - (1.0 / eta) * d
        soc = float(np.clip(soc, soc_min_kwh, soc_max_kwh))
        charge[i] = c
        discharge[i] = d
        soc_series[i] = soc

    c_s = pd.Series(charge, index=idx, name="bess_charge_kwh")
    d_s = pd.Series(discharge, index=idx, name="bess_discharge_kwh")
    soc_s = pd.Series(soc_series, index=idx, name="bess_soc_kwh")
    grid_import, grid_export = apply_coupling_topology(
        solar_ac_kwh, c_s, d_s, load_kwh, cfg,
    )
    return DispatchResult(
        charge_kwh=c_s,
        discharge_kwh=d_s,
        soc_kwh=soc_s,
        grid_import_kwh=grid_import,
        grid_export_kwh=grid_export,
    )
