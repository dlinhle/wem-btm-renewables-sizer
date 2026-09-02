"""Rule-based BESS dispatch (Option A — IRCR-aware reserve + window discharge).

Greedy by-interval dispatch with an IRCR-aware reserve, layered on top of the
SPEC §6.3 priority order. The "Option A" label refers to the dispatch policy
implemented in :func:`dispatch_rule` below; see the function docstring for the
priority list. Used by :func:`evaluate_year1` as the rule-based sweep
baseline, paired against :mod:`.dispatch_lp` (perfect-foresight LP) for an
upper-bound comparison on the same input data.

The hot per-interval state-update loop is extracted into
:func:`_dispatch_rule_kernel` so it can be JIT-compiled by Numba (optional
dependency, installed via the ``[accel]`` extra). When Numba is not
available the kernel still runs as pure Python — same arithmetic, no
speedup — so the package remains installable without it.
"""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..domain.types import BESSConfig
from .model import DispatchResult, apply_coupling_topology, soc_bounds


try:
    from numba import njit as _njit  # type: ignore[import-not-found]
    _HAS_NUMBA = True
except ImportError:
    _HAS_NUMBA = False

    def _njit(*args, **kwargs):
        """No-op fallback that mimics @njit when Numba isn't installed.

        Accepts both bare-decorator (``@_njit``) and call-decorator
        (``@_njit(cache=True)``) forms.
        """
        if args and callable(args[0]) and not kwargs:
            return args[0]
        return lambda f: f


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
    """Greedy by-interval dispatch with an **IRCR-aware reserve** (Option A).

    Priorities (SPEC §6.3, augmented per the Option A policy):
    1. Self-consume solar surplus (charge with surplus, up to limits).
    2. **IRCR-window discharge (fair-share)** — inside the Hot Season
       weekday IRCR window, discharge to load deficit regardless of price
       quartile. IRCR cost = ``median(top-12) MW × $/MW × ratios``, so the
       quantity we are minimising is the *median* of the post-dispatch top
       peaks, not the max. Pure greedy with a high-power BESS front-loads
       the early in-window intervals to zero import and leaves the later
       ones unshaved — those late, full-magnitude imports stay in the
       top-12 and pull the median back up. We therefore water-fill across
       the day's remaining IRCR slots: each in-window interval may use at
       most ``available_SoC / remaining_slots`` AC, levelling the imports
       across the window. With ample SoC the cap doesn't bind and behaviour
       is identical to pure greedy.
    3. **Reserved out-of-window discharge** — outside the IRCR window, the
       BESS may discharge in top-quartile-priced intervals BUT must leave
       enough SoC to fully discharge p_kwh AC for every remaining IRCR
       interval today. Without this reserve the battery is empty by 17:00
       on Hot Season weekdays and the IRCR median MW isn't shaved.
    4. Avoid grid-charging unless allow_grid_charge AND price is in the cheapest quartile.

    The IRCR window defaults match the cost-stack's window-proxy
    methodology (17:00-19:00 weekdays Dec-Mar). Callers should pass the
    site-specific overrides from ``cost_inputs.ircr``.

    **Expected IRCR shave is energy-bound, not power-bound.** For a
    2h-duration BESS (default ``OptimiserConfig.bess_c_rate = 0.5``,
    so ``power_kW = 0.5 × energy_kWh``), fair-share over a 2-hour
    window gives roughly ``0.8 × η × power_kW`` of median-MW shave —
    about ~77 % of the naive ``power_kW × TDL × Total`` upper bound.
    To approach the full upper bound, lengthen the duration via
    ``OptimiserConfig.bess_c_rate`` (e.g. ``0.25`` for 4h duration —
    enough usable energy to discharge full power across the entire
    window). The 80 % factor is the default SoC envelope (10-90 %);
    loosen via the ``system_assumptions.bess.soc_min_pct/max_pct``
    block in the cost-stack YAML.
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

    load_arr = load_kwh.to_numpy(copy=False).astype(np.float64, copy=False)
    solar_arr = solar_ac_kwh.to_numpy(copy=False).astype(np.float64, copy=False)
    n = len(idx)

    # Reserve in DC-side kWh: enough to discharge p_kwh AC for every
    # remaining IRCR-window interval today. To deliver p_kwh AC we need
    # p_kwh / eta DC stored. The reserve for the current interval excludes
    # itself when computing how much we can use outside the window.
    inv_eta = 1.0 / max(eta, 1e-9)

    charge, discharge, soc_series = _dispatch_rule_kernel(
        load_arr, solar_arr, mp.astype(np.float64, copy=False),
        in_ircr_window.astype(np.bool_, copy=False),
        ircr_remaining_today.astype(np.int64, copy=False),
        float(p_kwh), float(eta), float(inv_eta),
        float(soc_min_kwh), float(soc_max_kwh), float(soc),
        float(expensive_threshold), float(cheap_threshold),
        bool(cfg.allow_grid_charge),
    )

    c_s = pd.Series(charge, index=idx, name="bess_charge_kwh")
    d_s = pd.Series(discharge, index=idx, name="bess_discharge_kwh")
    soc_s = pd.Series(soc_series, index=idx, name="bess_soc_kwh")
    grid_import, grid_export = apply_coupling_topology(
        solar_ac_kwh, c_s, d_s, load_kwh, cfg,
    )
    # Curtailment falls out of the energy balance rather than being tracked:
    #   load + charge + export + curtail == solar + discharge + import
    # The rule dispatcher never curtails explicitly, but `apply_coupling_topology`
    # zeroes or caps export, and whatever that drops is curtailed in fact.
    curt_s = (
        (solar_ac_kwh + d_s + grid_import) - (load_kwh + c_s + grid_export)
    ).clip(lower=0.0).rename("curtailed_kwh")
    return DispatchResult(
        charge_kwh=c_s,
        discharge_kwh=d_s,
        soc_kwh=soc_s,
        grid_import_kwh=grid_import,
        grid_export_kwh=grid_export,
        curtailed_kwh=curt_s,
    )


@_njit(cache=True)
def _dispatch_rule_kernel(
    load_arr: np.ndarray,
    solar_arr: np.ndarray,
    mp: np.ndarray,
    in_ircr_window: np.ndarray,
    ircr_remaining_today: np.ndarray,
    p_kwh: float,
    eta: float,
    inv_eta: float,
    soc_min_kwh: float,
    soc_max_kwh: float,
    soc_init: float,
    expensive_threshold: float,
    cheap_threshold: float,
    allow_grid_charge: bool,
) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    """Per-interval state-update loop for :func:`dispatch_rule`.

    Pure-Python fallback when Numba is not installed; otherwise compiled
    once per process via ``@njit(cache=True)``. The compiled artefact is
    written to ``__pycache__`` so subsequent process launches skip the
    1-2 s JIT compile.

    Returns ``(charge, discharge, soc_series)`` as float64 ndarrays
    matching the shape of ``load_arr``. The wrapper rewraps these as
    pandas Series with the original index.
    """
    n = load_arr.shape[0]
    charge = np.zeros(n, dtype=np.float64)
    discharge = np.zeros(n, dtype=np.float64)
    soc_series = np.zeros(n, dtype=np.float64)
    soc = soc_init

    for i in range(n):
        l = load_arr[i]
        s = solar_arr[i]
        price = mp[i]
        net_pre = l - s
        c = 0.0
        d = 0.0
        if net_pre < 0.0:
            surplus = -net_pre
            headroom_ac = (soc_max_kwh - soc) * inv_eta
            if headroom_ac < 0.0:
                headroom_ac = 0.0
            c = surplus
            if p_kwh < c:
                c = p_kwh
            if headroom_ac < c:
                c = headroom_ac
        else:
            deficit = net_pre
            if in_ircr_window[i]:
                remaining = ircr_remaining_today[i]
                if remaining < 1:
                    remaining = 1
                fair_share_ac = (soc - soc_min_kwh) / remaining * eta
                if fair_share_ac < 0.0:
                    fair_share_ac = 0.0
                d = deficit
                if p_kwh < d:
                    d = p_kwh
                if fair_share_ac < d:
                    d = fair_share_ac
            elif price >= expensive_threshold:
                reserve_dc = ircr_remaining_today[i] * (p_kwh * inv_eta)
                usable_dc = soc - soc_min_kwh - reserve_dc
                if usable_dc < 0.0:
                    usable_dc = 0.0
                available_ac = usable_dc * eta
                d = deficit
                if p_kwh < d:
                    d = p_kwh
                if available_ac < d:
                    d = available_ac
            elif allow_grid_charge and price <= cheap_threshold:
                headroom_ac = (soc_max_kwh - soc) * inv_eta
                if headroom_ac < 0.0:
                    headroom_ac = 0.0
                c = p_kwh
                if headroom_ac < c:
                    c = headroom_ac
        soc = soc + eta * c - inv_eta * d
        if soc < soc_min_kwh:
            soc = soc_min_kwh
        elif soc > soc_max_kwh:
            soc = soc_max_kwh
        charge[i] = c
        discharge[i] = d
        soc_series[i] = soc

    return charge, discharge, soc_series
