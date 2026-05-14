"""Rule-based BESS dispatch. SPEC §6.3."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..domain.types import BESSConfig
from .model import DispatchResult, apply_coupling_topology, soc_bounds


def dispatch_rule(
    load_kwh: pd.Series,
    solar_ac_kwh: pd.Series,
    cfg: BESSConfig,
    marginal_price_per_kwh: pd.Series | None = None,
) -> DispatchResult:
    """Greedy by-interval dispatch.

    Priorities (SPEC §6.3):
    1. Self-consume solar surplus (charge with surplus, up to limits).
    2. Discharge to cover load in expensive intervals (top quartile of marginal price).
    3. Avoid grid-charging unless allow_grid_charge AND price is in the cheapest quartile.
    4. Export surplus (capped at export_cap).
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

    load_arr = load_kwh.to_numpy(copy=False)
    solar_arr = solar_ac_kwh.to_numpy(copy=False)
    n = len(idx)
    charge = np.zeros(n)
    discharge = np.zeros(n)
    soc_series = np.zeros(n)

    for i in range(n):
        l = float(load_arr[i])
        s = float(solar_arr[i])
        price = mp[i]
        net_pre = l - s  # >0 = import needed, <0 = surplus
        c = 0.0
        d = 0.0
        if net_pre < 0:
            # surplus solar — charge BESS first
            surplus = -net_pre
            # Headroom in kWh (AC-side energy that fits given η)
            headroom_ac = max(0.0, (soc_max_kwh - soc) / max(eta, 1e-9))
            c = min(surplus, p_kwh, headroom_ac)
        else:
            # deficit — discharge if expensive enough
            if price >= expensive_threshold:
                available_ac = max(0.0, (soc - soc_min_kwh) * eta)
                d = min(net_pre, p_kwh, available_ac)
            # Optional grid-charge during cheapest quartile when load light & solar zero
            elif cfg.allow_grid_charge and price <= cheap_threshold:
                headroom_ac = max(0.0, (soc_max_kwh - soc) / max(eta, 1e-9))
                c = min(p_kwh - 0, headroom_ac)
        # Update SoC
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
