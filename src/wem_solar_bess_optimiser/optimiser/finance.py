"""NPV / IRR / payback. SPEC §7.5A."""
from __future__ import annotations

from typing import Optional

import numpy as np
import numpy_financial as npf


def npv(cashflows: list[float], discount_rate: float) -> float:
    """NPV with cashflows[0] = year-0 capex (negative), cashflows[t] = year-t net."""
    return float(npf.npv(discount_rate, cashflows))


def irr(cashflows: list[float]) -> Optional[float]:
    try:
        v = float(npf.irr(cashflows))
        if np.isnan(v) or np.isinf(v):
            return None
        return v
    except Exception:
        return None


def payback_years(cashflows: list[float]) -> Optional[float]:
    """Simple (un-discounted) payback. Returns None if never recovered."""
    cum = 0.0
    for y, cf in enumerate(cashflows):
        prev = cum
        cum += cf
        if prev < 0 <= cum:
            # interpolate
            return y - 1 + (-prev) / (cum - prev) if cum != prev else float(y)
    return None


def small_scale_solar_discount(
    solar_dc_kw: float,
    project_start_cy: int,
    per_kw_discount: float,
    phaseout_cy: int,
) -> float:
    if solar_dc_kw >= 100.0:
        return 0.0
    if project_start_cy >= phaseout_cy:
        return 0.0
    return per_kw_discount * solar_dc_kw


def small_scale_bess_discount(
    bess_energy_kwh: float,
    project_start_cy: int,
    per_kwh_discount: float,
    phaseout_cy: int,
) -> float:
    if bess_energy_kwh >= 100.0:
        return 0.0
    if project_start_cy >= phaseout_cy:
        return 0.0
    return per_kwh_discount * bess_energy_kwh


def compute_capex_year0(
    finance,
    solar,
    bess,
    project_start_cy: int,
    stc_phaseout_cy: int,
) -> tuple[float, dict]:
    """Total year-0 capex (after small-scale STC discounts). Returns (capex, breakdown).

    The balance-of-system (BoS) fixed charge is only applied when a non-trivial
    system is being installed. The sweep clamps zero configs to 0.0001 (kW/kWh)
    to avoid divide-by-zero downstream; treating those as "no install" zeroes
    the BoS so the baseline cashflow is a true no-system reference.
    """
    has_real_system = (solar.dc_kw >= 1.0) or (bess.energy_kwh >= 1.0)
    cap_solar = finance.capex_solar_per_kw * solar.dc_kw
    cap_bess_e = finance.capex_bess_per_kwh * bess.energy_kwh
    cap_bess_p = finance.capex_bess_per_kw * bess.power_kw
    cap_bos = finance.capex_bos_fixed if has_real_system else 0.0
    disc_solar = small_scale_solar_discount(
        solar.dc_kw, project_start_cy, finance.solar_stc_discount_per_kw, stc_phaseout_cy
    )
    disc_bess = small_scale_bess_discount(
        bess.energy_kwh, project_start_cy, finance.bess_stc_discount_per_kwh, stc_phaseout_cy
    )
    total = cap_solar + cap_bess_e + cap_bess_p + cap_bos - disc_solar - disc_bess
    return total, {
        "capex_solar": cap_solar,
        "capex_bess_energy": cap_bess_e,
        "capex_bess_power": cap_bess_p,
        "capex_bos": cap_bos,
        "discount_solar": -disc_solar,
        "discount_bess": -disc_bess,
        "year0_total": total,
    }
