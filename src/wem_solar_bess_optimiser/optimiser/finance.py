"""NPV / IRR / payback. SPEC §7.5A."""
from __future__ import annotations

import math
from datetime import date as _date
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
    # SRES eligibility cap. Systems strictly above 100 kW earn no rebate; a
    # 100 kW system is treated as eligible (rebate applies *at* 100 kW).
    if solar_dc_kw > 100.0:
        return 0.0
    if project_start_cy >= phaseout_cy:
        return 0.0
    return per_kw_discount * solar_dc_kw


# CER Cheaper Home Batteries Program — SRES/STC capex rebate for batteries.
# https://cer.gov.au/schemes/renewable-energy-target/small-scale-renewable-energy-scheme/
#   small-scale-technology-certificates/calculate-small-scale-technology-certificate-entitlements
#
# STC deeming factor (certificates per kWh of eligible usable capacity), by
# install period. Rows are (year, month_lo, month_hi_inclusive, factor, tapered).
# From 1 May 2026 the entitlement is tapered across capacity bands (below);
# earlier periods are flat on the first 50 kWh. The scheme ends after 2030, so
# installs in/after ``phaseout_cy`` (2031 default) earn nothing.
_BESS_STC_SCHEDULE: list[tuple[int, int, int, float, bool]] = [
    (2025, 1, 12, 9.3, False),
    (2026, 1, 4, 8.4, False),
    (2026, 5, 12, 6.8, True),
    (2027, 1, 6, 5.7, True),
    (2027, 7, 12, 5.2, True),
    (2028, 1, 6, 4.6, True),
    (2028, 7, 12, 4.1, True),
    (2029, 1, 6, 3.6, True),
    (2029, 7, 12, 3.1, True),
    (2030, 1, 6, 2.6, True),
    (2030, 7, 12, 2.1, True),
]

# Tapered capacity bands (from 1 May 2026): (upper_kwh, weight). Each kWh in a
# band earns ``weight`` × factor certificates. Bands cap at 50 kWh, so effective
# capacity flattens at 14×1.0 + 14×0.6 + 22×0.15 = 25.7 kWh-eq for C ≥ 50 kWh —
# this is what holds the rebate flat across 50→100 kWh.
_BESS_STC_BANDS: list[tuple[float, float]] = [(14.0, 1.00), (28.0, 0.60), (50.0, 0.15)]
_BESS_STC_CAP_KWH = 50.0  # certificates earned only on the first 50 kWh
_BESS_STC_MAX_ELIGIBLE_KWH = 100.0  # systems larger than this earn nothing

# Default gap between the sizing decision and battery commissioning. The STC
# deeming factor is set by the *install* date, not the historical load window,
# so we default it to this many months from today.
_STC_DEFAULT_LEAD_MONTHS = 6


def default_stc_install_date() -> tuple[int, int]:
    """(year, month) of the assumed BESS install — today + lead time."""
    today = _date.today()
    m = today.month - 1 + _STC_DEFAULT_LEAD_MONTHS
    return today.year + m // 12, m % 12 + 1


def resolve_stc_install_date(finance) -> tuple[int, int]:
    """(year, month) that sets the BESS STC deeming factor.

    Uses the explicit ``stc_install_year``/``stc_install_month`` on the finance
    config when both are set; otherwise defaults to ``default_stc_install_date``.
    """
    year = getattr(finance, "stc_install_year", None)
    month = getattr(finance, "stc_install_month", None)
    if year is not None and month is not None:
        return int(year), int(month)
    return default_stc_install_date()


def _bess_stc_factor(
    install_year: int, install_month: int, phaseout_cy: int
) -> tuple[float, bool]:
    """Return ``(factor, tapered)`` for an install date, or ``(0.0, True)``.

    Installs in/after ``phaseout_cy`` (scheme end) or before the earliest
    scheduled period earn no certificates.
    """
    if install_year >= phaseout_cy:
        return 0.0, True
    for year, m_lo, m_hi, factor, tapered in _BESS_STC_SCHEDULE:
        if year == install_year and m_lo <= install_month <= m_hi:
            return factor, tapered
    return 0.0, True


def _bess_stc_effective_kwh(energy_kwh: float, tapered: bool) -> float:
    """Certificate-earning "effective" capacity (kWh-equivalent).

    Tapered path weights each capacity band (0-14/14-28/28-50 kWh); flat path
    counts the first 50 kWh at full weight. Both cap at 50 kWh.
    """
    if not tapered:
        return min(energy_kwh, _BESS_STC_CAP_KWH)
    effective = 0.0
    lo = 0.0
    for hi, weight in _BESS_STC_BANDS:
        effective += max(0.0, min(energy_kwh, hi) - lo) * weight
        lo = hi
    return effective


def small_scale_bess_discount(
    bess_energy_kwh: float,
    install_year: int,
    install_month: int,
    stc_price: float,
    phaseout_cy: int,
) -> float:
    """Year-0 BESS STC rebate ($) under the CER Cheaper Home Batteries Program.

    ``STCs = floor(effective_kwh × factor)`` (CER issues whole certificates),
    ``rebate = STCs × stc_price``. Batteries above
    ``_BESS_STC_MAX_ELIGIBLE_KWH`` (100 kWh) are ineligible and earn $0.
    """
    if bess_energy_kwh > _BESS_STC_MAX_ELIGIBLE_KWH:
        return 0.0
    factor, tapered = _bess_stc_factor(install_year, install_month, phaseout_cy)
    if factor <= 0.0:
        return 0.0
    effective_kwh = _bess_stc_effective_kwh(bess_energy_kwh, tapered)
    stcs = math.floor(effective_kwh * factor)
    return stcs * stc_price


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
    # BESS capex is a single all-in $/kWh (energy + power conversion); there is
    # no separate $/kW power line — the headline $/kWh already includes it.
    cap_bess_e = finance.bess_capex_per_kwh_for(bess.energy_kwh) * bess.energy_kwh
    cap_bos = finance.capex_bos_fixed if has_real_system else 0.0
    disc_solar = small_scale_solar_discount(
        solar.dc_kw, project_start_cy, finance.solar_stc_discount_per_kw, stc_phaseout_cy
    )
    install_year, install_month = resolve_stc_install_date(finance)
    disc_bess = small_scale_bess_discount(
        bess.energy_kwh,
        install_year,
        install_month,
        finance.bess_stc_price_per_certificate,
        stc_phaseout_cy,
    )
    total = cap_solar + cap_bess_e + cap_bos - disc_solar - disc_bess
    return total, {
        "capex_solar": cap_solar,
        "capex_bess_energy": cap_bess_e,
        "capex_bos": cap_bos,
        "discount_solar": -disc_solar,
        "discount_bess": -disc_bess,
        "year0_total": total,
    }
