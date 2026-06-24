"""Western Power tariff reference tables, extracted from the
2026-27 Price List and cross-checked against the user's calculator workbook.

Everything here is per-tariff network-pricing context that doesn't fit in the
generic price-list JSON: TOU classifications (per hour-of-day for weekday and
weekend), metering charges (M-code lookup + small/large bands), distance-based
demand length charges by pricing zone, and the TNI → pricing zone map.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional


# ---------------------------------------------------------------------------
# Per-tariff TOU classification, weekday + weekend × 24 hours.
# Strings are normalised to lower-snake-case bands used by the rest of the
# code: "on_peak", "shoulder", "off_peak", "overnight", "super_off_peak",
# "anytime".
#
# Public holidays: this module uses ``dayofweek`` only — it does not consult a
# public-holiday calendar. SPEC §888 explicitly accepts this simplification:
# WP rules differ across RTs (RT5-RT8 / RT17-RT22 treat public holidays as
# weekends; RT3/RT4/RT15/RT16 treat them as weekdays) and the error from
# ignoring ~10 public-holiday days/year is small compared to the energy-cost
# uncertainty already in the model. Revisit if/when a holiday calendar lands.
# ---------------------------------------------------------------------------

_OFF = "off_peak"
_ON = "on_peak"
_SH = "shoulder"
_OV = "overnight"
_SO = "super_off_peak"
_AT = "anytime"

# Each entry is a 24-tuple, hours 0..23.
WEEKDAY_TOU: dict[str, tuple[str, ...]] = {
    "RT1":  (_AT,) * 24,
    "RT2":  (_AT,) * 24,
    # RT3/RT15: on-peak 07:00–21:00 (PDF Tables 5.1 / 5.4).
    "RT3":  (_OFF,)*7 + (_ON,)*14 + (_OFF,)*3,
    "RT15": (_OFF,)*7 + (_ON,)*14 + (_OFF,)*3,
    # RT4/RT16: on-peak 08:00–22:00 (PDF Tables 5.1 / 5.4).
    "RT4":  (_OFF,)*8 + (_ON,)*14 + (_OFF,)*2,
    "RT16": (_OFF,)*8 + (_ON,)*14 + (_OFF,)*2,
    "RT5":  (_OFF,)*15 + (_ON,)*6 + (_OFF,)*3,        # 15:00–21:00 On
    "RT6":  (_OFF,)*15 + (_ON,)*6 + (_OFF,)*3,
    "RT7":  (_OFF,)*15 + (_ON,)*6 + (_OFF,)*3,
    "RT8":  (_OFF,)*15 + (_ON,)*6 + (_OFF,)*3,
    "RT13": (_AT,) * 24,
    "RT14": (_AT,) * 24,
    # RT17/RT18: 3-band TOU per PDF Table 5.5 — off 00–12, shoulder 12–15,
    # on 15–21, off 21–24. Previously coded as 2-band, dropping the shoulder.
    "RT17": (_OFF,)*12 + (_SH,)*3 + (_ON,)*6 + (_OFF,)*3,
    "RT18": (_OFF,)*12 + (_SH,)*3 + (_ON,)*6 + (_OFF,)*3,
    # RT19/RT20: 3-band TOU per PDF Table 5.6 / 5.7 — off 00–12, shoulder 12–15,
    # on 15–21, off 21–24. Same structure as RT17/RT18; the shoulder band was
    # previously dropped (coded 2-band), leaving Table 8.2's shoulder rate unused.
    "RT19": (_OFF,)*12 + (_SH,)*3 + (_ON,)*6 + (_OFF,)*3,
    "RT20": (_OFF,)*12 + (_SH,)*3 + (_ON,)*6 + (_OFF,)*3,
    # RT21/RT22 weekday: overnight 23–04, off 04–07, shoulder 07–15,
    # on 15–21, off 21–23 (PDF Table 5.8). Previously had hour 6 mis-coded
    # as shoulder.
    "RT21": (_OV,)*4 + (_OFF,)*3 + (_SH,)*8 + (_ON,)*6 + (_OFF,)*2 + (_OV,)*1,
    "RT22": (_OV,)*4 + (_OFF,)*3 + (_SH,)*8 + (_ON,)*6 + (_OFF,)*2 + (_OV,)*1,
    # RT34-RT37: 5-band TOU per workbook TariffHrs cols W-Z.
    "RT34": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT35": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT36": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT37": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
}

# Weekend hour-of-day classification per the 2026-27 Price List. Until this
# table was made explicit the code used a blanket "everything that isn't
# anytime is off_peak on weekends" rule, which under-billed RT34-RT37
# (whose TOU bands apply Mon-Sun per Tables 5.10-5.12) and dropped the
# RT21/RT22 overnight band (Table 5.8) entirely. The shapes below come
# directly from the PDF.
WEEKEND_TOU: dict[str, tuple[str, ...]] = {
    # Flat-rate tariffs — anytime on weekends as on weekdays.
    "RT1":  (_AT,) * 24,
    "RT2":  (_AT,) * 24,
    "RT13": (_AT,) * 24,
    "RT14": (_AT,) * 24,
    # RT3 / RT4 / RT15 / RT16 — weekends are OFF-PEAK all day. PDF Tables 5.1 /
    # 5.4 define the on-peak window for Monday–Friday only; the Saturday–Sunday
    # column reads "Off-Peak / All times". (Previously mis-coded with the weekday
    # on-peak shape, over-billing weekend consumption.)
    "RT3":  (_OFF,) * 24,
    "RT15": (_OFF,) * 24,
    "RT4":  (_OFF,) * 24,
    "RT16": (_OFF,) * 24,
    # RT5-RT8 — weekend = off-peak entire day (Tables 5.2 / 5.3 / 5.5 / 5.6).
    "RT5":  (_OFF,) * 24,
    "RT6":  (_OFF,) * 24,
    "RT7":  (_OFF,) * 24,
    "RT8":  (_OFF,) * 24,
    # RT17-RT20 — weekend = off-peak entire day (Tables 5.5 / 5.7).
    "RT17": (_OFF,) * 24,
    "RT18": (_OFF,) * 24,
    "RT19": (_OFF,) * 24,
    "RT20": (_OFF,) * 24,
    # RT21 weekend — overnight 23:00-04:00 + off-peak 04:00-23:00 (Table 5.8).
    # Previously coded as off_peak × 24, so the overnight band was never billed.
    "RT21": (_OV,)*4 + (_OFF,)*19 + (_OV,)*1,
    # RT22 weekend — super-off-peak 23:00-04:00 + off-peak 04:00-23:00 (Table 5.9
    # labels the weekend overnight window "Super Off-Peak", unlike RT21). RT22's
    # overnight / super-off-peak / off-peak rates are all equal, so this is a
    # label-accuracy fix with no billing effect.
    "RT22": (_SO,)*4 + (_OFF,)*19 + (_SO,)*1,
    # RT34-RT37 — 5-band TOU applies Mon-Sun per Tables 5.10 / 5.11 / 5.12.
    # Same shape as weekday.
    "RT34": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT35": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT36": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
    "RT37": (_OFF,)*6 + (_SH,)*3 + (_SO,)*6 + (_ON,)*6 + (_SH,)*2 + (_OFF,)*1,
}


# ---------------------------------------------------------------------------
# Metering charges — PDF Tables 8.14 + 8.15 (2026-27 Price List).
# Total metering = Table 8.14 charge (per reference tariff) + Table 8.15
# charge (per metering reference service / M-code). Both are c/day per
# revenue meter.
#
# NOTE on M-code selection per RT: the PDF states the applicable metering
# reference service is defined in Appendix E (a separate ERA document), or
# may be selected by the retailer. This file keeps a 2-tuple of plausible
# M-codes per RT plus a 50 MWh small-vs-large band threshold; the threshold
# is a stand-in until Appendix E is reviewed. See the open audit item
# tracking the Appendix E lookup. The values in the lookup tables below
# match the PDF exactly — once Appendix E is decoded, only the selection
# rule will change, not the per-M-code rates.
# ---------------------------------------------------------------------------

# Table 8.14 — per-reference-tariff metering charge (c/revenue-meter/day).
METER_T814_C_PER_DAY: dict[str, float] = {
    "RT1": 11.886, "RT2": 12.545, "RT3": 12.359, "RT4": 19.494,
    "RT5": 21.492, "RT6": 21.492, "RT7": 21.492, "RT8": 21.492,
    "RT11": 21.492,
    "RT13": 11.886, "RT14": 12.545, "RT15": 12.359, "RT16": 19.494,
    "RT17": 21.492, "RT18": 21.492, "RT19": 21.492, "RT20": 21.492,
    "RT21": 21.492, "RT22": 21.492,
    "RT34": 12.545, "RT35": 11.886, "RT36": 12.545, "RT37": 11.886,
    "RT38": 21.492, "RT39": 21.492, "RT40": 21.492, "RT41": 21.492,
}

# Table 8.15 — per-M-code (metering reference service) charge in c/day.
# The PDF splits M7 and M14 into SIM (single-element interval module) and
# AMI (advanced metering infrastructure) variants. AMI is the contemporary
# default for behind-the-meter sites; the SIM variant applies to legacy
# installations and is significantly more expensive. Tracking AMI here as
# the default for "M7" / "M14" with the SIM rate parked alongside.
METER_T815_C_PER_DAY: dict[str, float] = {
    "M1":   3.613,  "M2":   3.613,  "M3":  41.244,  "M4":  82.490,
    "M5":  22.039,  "M6":  22.039,  "M7":   3.613,  "M7-SIM": 191.058,
    "M8":   3.613,  "M9":   3.613,  "M10": 41.244,  "M11": 82.490,
    "M12": 22.039,  "M13": 22.039,  "M14":  3.613,  "M14-SIM": 191.058,
    "M15":  0.000,  "M17": 991.603, "M18": 97.451,
    "M19": 991.603, "M20": 97.451,
}

# (M-code-when-≤50MWh, M-code-when->50MWh) per tariff.
#
# The 50 MWh threshold IS the published rule. ERA Appendix E §E.1.2 (page 73)
# explicitly says: "The standard metering service ... will vary depending on
# whether the throughput at the connection point is greater or lower than
# 50 MWh/a. The reference service (metering) denoted * ... is the 'standard'
# reference service (metering) for connection points with throughput lower
# than 50 MWh/a. ... denoted ** ... for connection points with throughput
# equal to or greater than 50 MWh/a." So the small/large 2-tuple structure
# below is PDF-correct, not a workbook artefact.
#
# Verified against Appendix E Table E.1.2 (small * / large ** column ticks)
# using the RT → A/C-service map from Price List Appendix A Table A.4
# (page 72-73). Every supported RT is now PDF-aligned:
#   RT1 (A1)   M1, M4    RT11 (B1)  large=M4 only (small undefined)
#   RT2 (A2)   M1, M4    RT13 (C1)  M8, M11
#   RT3 (A3)   M2, M4    RT14 (C2)  M8, M11
#   RT4 (A4)   M2, M4    RT15 (C3)  M9, M11
#   RT5 (A5)   M5, M6    RT16 (C4)  M9, M11
#   RT6 (A6)   M3, M4    RT17 (A12) M2, M4
#   RT7 (A7)   M5, M6    RT18 (A13) M2, M4
#   RT8 (A8)   M3, M4    RT19 (A14) M2, M4
#                        RT20 (A15) M2, M4
#                        RT21 (A16) M2, M4
#                        RT22 (A17) M2, M4
#                        RT34 (A19) M5, M6   ← super off-peak: remote read
#                        RT35 (A18) M5, M6
#                        RT36 (A21) M5, M6
#                        RT37 (A20) M5, M6
_METER_MCODE_BY_TARIFF: dict[str, tuple[str, str]] = {
    "RT1": ("M1", "M4"), "RT2": ("M1", "M4"), "RT3": ("M2", "M4"), "RT4": ("M2", "M4"),
    "RT5": ("M5", "M6"), "RT6": ("M3", "M4"), "RT7": ("M5", "M6"), "RT8": ("M3", "M4"),
    "RT11": ("M4", "M4"),
    "RT13": ("M8", "M11"), "RT14": ("M8", "M11"), "RT15": ("M9", "M11"), "RT16": ("M9", "M11"),
    "RT17": ("M2", "M4"), "RT18": ("M2", "M4"), "RT19": ("M2", "M4"), "RT20": ("M2", "M4"),
    "RT21": ("M2", "M4"), "RT22": ("M2", "M4"),
    # RT34-RT37 are super-off-peak TOU tariffs (A18/A19/A20/A21). Appendix E
    # ticks M5/M6 as their standard service — interval remote-read meters,
    # which super-off-peak rate structures require. Previously coded as the
    # generic manual-read TOU default (M2/M4), under-billing small-band
    # metering by ~$60/yr and over-billing large-band by ~$197/yr per meter.
    "RT34": ("M5", "M6"), "RT35": ("M5", "M6"), "RT36": ("M5", "M6"), "RT37": ("M5", "M6"),
}

_ANNUAL_MWH_THRESHOLD = 50.0


def metering_c_per_day(tariff: str, annual_mwh: float) -> float:
    """Daily metering charge in c/day for ``tariff``.

    Per PDF page 50: ``total = Table 8.14[tariff] + Table 8.15[M-code]``.
    The M-code selection rule (small vs large band by ``annual_mwh``) is
    a stand-in until Appendix E is reviewed; the per-RT and per-M-code
    rate values match the PDF exactly.
    """
    t814 = METER_T814_C_PER_DAY.get(tariff, 0.0)
    small_code, large_code = _METER_MCODE_BY_TARIFF.get(tariff, ("M4", "M4"))
    code = small_code if annual_mwh <= _ANNUAL_MWH_THRESHOLD else large_code
    return t814 + METER_T815_C_PER_DAY.get(code, 0.0)


# ---------------------------------------------------------------------------
# Demand length charges — Tables 8.12 / 8.13 of the WP 2026-27 Price List.
# Applies to RT5, RT6, RT7, RT8, RT11 above 1,000 kVA at length-billed sites.
# Two bands: first 10 km, length over 10 km. Each in c/kVA/km/day.
# ---------------------------------------------------------------------------

# Pricing zone → (rate_first_10km, rate_above_10km) in c/kVA/km/day.
# Values refreshed from the 2026-27 Price List (Tables 8.12 and 8.13).
DEMAND_LENGTH_RATES_LT_7000_KVA: dict[str, tuple[float, float]] = {
    "CBD":    (0.000, 0.000),
    "Urban":  (2.178, 1.538),
    "Mining": (0.466, 0.326),
    "Mixed":  (1.017, 0.702),
    "Rural":  (0.633, 0.441),
}

DEMAND_LENGTH_RATES_GT_7000_KVA: dict[str, tuple[float, float]] = {
    "CBD":    (0.000, 0.000),
    "Urban":  (1.865, 1.309),
    "Mining": (0.403, 0.281),
    "Mixed":  (0.875, 0.607),
    "Rural":  (0.549, 0.377),
}


def demand_length_charge_aud(
    pricing_zone: str,
    distance_km: float,
    peak_kva: float,
    days: int = 365,
) -> float:
    """Annual demand length charge (AUD). Zero if peak < 1000 kVA."""
    if peak_kva <= 1000.0:
        return 0.0
    excess_kva = peak_kva - 1000.0
    rates = (
        DEMAND_LENGTH_RATES_GT_7000_KVA if peak_kva > 7000.0
        else DEMAND_LENGTH_RATES_LT_7000_KVA
    )
    first_rate, over_rate = rates.get(pricing_zone, (0.0, 0.0))
    first_km = min(distance_km, 10.0)
    over_km = max(0.0, distance_km - 10.0)
    cents = excess_kva * (first_rate * first_km + over_rate * over_km) * days
    return cents / 100.0


# ---------------------------------------------------------------------------
# RT7/RT8 administration charges — Table 8.17 of the 2026-27 Price List.
# Flat daily charge in cents/day, tier-banded by chargeable demand.
# ---------------------------------------------------------------------------

RT7_RT8_ADMIN_C_PER_DAY: dict[str, float] = {
    "LT_7000": 6758.157,
    "GE_7000": 11770.090,
}


# ---------------------------------------------------------------------------
# RT8 LV component — Table 8.18 of the 2026-27 Price List.
# RT8 customers connect at LV rather than HV at the zone substation, so they
# pay an additional fixed + per-kVA daily charge on top of the RT7-style
# structure (PDF §5.6.1c-d).
# ---------------------------------------------------------------------------

RT8_LV_FIXED_C_PER_DAY: float = 1407.495
RT8_LV_VARIABLE_C_PER_KVA_DAY: float = 13.723


# ---------------------------------------------------------------------------
# ENUM (Excess network usage multiplier) — Table 8.25.
# Applies to RT7, RT8, RT11, TRT1, TRT2, TRT3. The PDF lists seven 3-letter
# substation codes that carry a higher penalty (mostly Goldfields and
# regional zone substations); every other TNI uses ENUM = 1.
# ---------------------------------------------------------------------------

_HIGH_ENUM_SUBSTATIONS: frozenset[str] = frozenset({
    "ALB", "BKF", "BLD", "BNY", "PCY", "PKS", "WKT",
})


def enum_for_tni(tni: str | None) -> float:
    """Return the Table 8.25 ENUM factor for a customer TNI.

    The price-list table is keyed by 3-letter substation suffix. TNIs in
    this codebase are 4-letter strings starting with ``W`` (e.g. ``WALB``);
    the leading prefix is stripped before lookup.
    """
    if not tni:
        return 1.0
    suffix = tni[1:] if len(tni) >= 4 and tni[0] in {"W", "T"} else tni
    return 2.5 if suffix.upper() in _HIGH_ENUM_SUBSTATIONS else 1.0


# ---------------------------------------------------------------------------
# TNI → pricing zone, from `2026 Price Tables` B113:D236.
# (Excerpt — the full list lives in this dict so RT5/6/7/8 length-charge math
# and any future zone-specific logic can resolve a customer's connection point
# without round-tripping the workbook.)
# ---------------------------------------------------------------------------

TNI_TO_PRICING_ZONE: dict[str, str] = {
    # CBD
    "WCKT": "CBD", "WFRT": "CBD", "WHAY": "CBD", "WMIL": "CBD", "WWNT": "CBD",
    # Mining
    "WBKF": "Mining", "WBLD": "Mining", "WBNY": "Mining", "WWKT": "Mining",
    # Mixed
    "WALB": "Mixed", "WBOD": "Mixed", "WBUH": "Mixed", "WBSN": "Mixed",
    "WBYF": "Mixed", "WCAP": "Mixed", "WCPN": "Mixed", "WDTN": "Mixed",
    "WDUR": "Mixed", "WENB": "Mixed", "WGTN": "Mixed", "WMRR": "Mixed",
    "WMUC": "Mixed", "WNOR": "Mixed", "WPIC": "Mixed", "WRAN": "Mixed",
    "WSVY": "Mixed", "WYCP": "Mixed", "WYLN": "Mixed", "WSNX": "Mixed",
    # Rural
    "WBDE": "Rural", "WBNP": "Rural", "WBTN": "Rural", "WCAR": "Rural",
    "WKMC": "Rural", "WCOE": "Rural", "WCLP": "Rural", "WCUN": "Rural",
    "WKAT": "Rural", "WKEL": "Rural", "WKOJ": "Rural", "WKDN": "Rural",
    "WMJP": "Rural", "WMRV": "Rural", "WMER": "Rural", "WMOR": "Rural",
    "WMBR": "Rural", "WNGN": "Rural", "WPNJ": "Rural", "WRGN": "Rural",
    "WTSG": "Rural", "WWGP": "Rural", "WWAG": "Rural", "WWUN": "Rural", "WYER": "Rural",
    # Urban
    "WAMT": "Urban", "WARK": "Urban", "WAPM": "Urban", "WBCT": "Urban",
    "WBCH": "Urban", "WBEL": "Urban", "WBTY": "Urban", "WBIB": "Urban",
    "WBPM": "Urban", "WCVE": "Urban", "WCLN": "Urban", "WCKN": "Urban",
    "WCCT": "Urban", "WCOL": "Urban", "WCTE": "Urban", "WEDD": "Urban",
    "WFFD": "Urban", "WGNL": "Urban", "WHFS": "Urban", "WHZM": "Urban",
    "WHBK": "Urban", "WHEP": "Urban", "WJTE": "Urban", "WJDP": "Urban",
    "WKDA": "Urban", "WKBA": "Urban", "WKDL": "Urban", "WLDE": "Urban",
    "WMDN": "Urban", "WMLG": "Urban", "WMHA": "Urban", "WMAG": "Urban",
    "WMSR": "Urban", "WMSS": "Urban", "WMCR": "Urban", "WMED": "Urban",
    "WMJX": "Urban", "WMOY": "Urban", "WMUL": "Urban", "WMWR": "Urban",
    "WMDY": "Urban", "WMUR": "Urban", "WMYR": "Urban", "WNED": "Urban",
    "WNBH": "Urban", "WNFL": "Urban", "WNPH": "Urban", "WOCN": "Urban",
    "WOPK": "Urban", "WPBY": "Urban", "WPCY": "Urban", "WRTN": "Urban",
    "WRVE": "Urban", "WROH": "Urban", "WSPA": "Urban", "WSPK": "Urban",
    "WSFT": "Urban", "WSNR": "Urban", "WTTS": "Urban", "WUNI": "Urban",
    "WVPA": "Urban", "WWAI": "Urban", "WWGA": "Urban", "WWNO": "Urban",
    "WWEL": "Urban", "WWDN": "Urban", "WWLN": "Urban", "WYKE": "Urban",
}


def pricing_zone_for_tni(tni: str) -> str:
    """Return the pricing zone for a TNI ('Urban' fallback if unknown)."""
    return TNI_TO_PRICING_ZONE.get(tni.upper(), "Urban")


# ---------------------------------------------------------------------------
# Discount Factor for RT5 / RT6 demand charge, per WP 2026-27 Price List
# (Table 5.2 §5.3.2 — DF = 30%, unchanged from prior years):
# For MD < 1000 kVA          : (E_off_peak / E_total) * 0.3
# For 1000 <= MD < 1500 kVA  : ((1500 - MD)/500) * (E_off_peak / E_total) * 0.3
# For MD >= 1500 kVA         : 0
# ---------------------------------------------------------------------------

DISCOUNT_FACTOR_RT5_RT6 = 0.30


def rt5_rt6_discount_share(peak_kva: float, off_peak_fraction: float) -> float:
    """Return the proportion of the demand charge to discount (0..0.3)."""
    if peak_kva >= 1500.0:
        return 0.0
    if peak_kva < 1000.0:
        return off_peak_fraction * DISCOUNT_FACTOR_RT5_RT6
    return ((1500.0 - peak_kva) / 500.0) * off_peak_fraction * DISCOUNT_FACTOR_RT5_RT6


# ---------------------------------------------------------------------------
# Demand-basis: how to derive the kVA the tariff bills against.
# ---------------------------------------------------------------------------

DEMAND_BASIS_BY_TARIFF: dict[str, str] = {
    # Annual rolling 12-month max (workbook H3 = MAX over the year for these).
    "RT5": "annual_max", "RT6": "annual_max",
    "RT7": "annual_max", "RT8": "annual_max",
    # Monthly On-Peak max averaged across months (workbook SUMPRODUCT pattern).
    "RT19": "monthly_on_peak_max",
    "RT20": "monthly_on_peak_max",
    "RT36": "monthly_on_peak_max",
    "RT37": "monthly_on_peak_max",
    # Tariffs with no demand charge per the 2026-27 Price List (Table 8.1).
    # RT2 and RT18 were previously defaulted to monthly_max as a defensive
    # placeholder; neither has a demand rate in the PDF, so "none" is correct
    # and avoids accidentally billing demand if a stray rate ever appears.
    "RT1": "none", "RT2": "none",
    "RT13": "none", "RT14": "none",
    "RT17": "none", "RT18": "none",
    "RT21": "none", "RT22": "none",
    "RT34": "none", "RT35": "none",
}


def demand_basis_for(tariff: str) -> str:
    return DEMAND_BASIS_BY_TARIFF.get(tariff, "monthly_max")


# ---------------------------------------------------------------------------
# Per-tariff demand BILLING UNIT.
# Most demand-billed tariffs charge against the peak in kVA, but per the
# 2026-27 Price List a small number bill against kW instead:
#   * RT19 — §5.13b: demand charge expressed in $/kW/day
#   * RT37 — §5.19b: demand charge expressed in $/kW/day
# All other demand-billed tariffs (RT5/RT6/RT7/RT8/RT15/RT16/RT20/RT36) bill
# in kVA. The eligibility envelope continues to express peak in kVA because
# that's how the PDF and Tariff Structure Statement publish the bands.
# ---------------------------------------------------------------------------

DEMAND_UNIT_BY_TARIFF: dict[str, str] = {
    "RT19": "kW",
    "RT37": "kW",
    # Anything not listed defaults to "kVA" via demand_unit_for().
}


def demand_unit_for(tariff: str) -> str:
    """Return ``"kW"`` or ``"kVA"`` — the unit the tariff's demand rate uses."""
    return DEMAND_UNIT_BY_TARIFF.get(tariff, "kVA")
