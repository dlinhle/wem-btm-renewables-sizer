"""Network charges from the vendored Western Power price list (active FY 2026/27).

SPEC §5.1, §10A, §11.

This module is a **self-contained** network-charges calculator that reads the
vendored ``data/price_lists/<FY>/`` outputs. The spec (§10A.3, §11.1) envisages
wrapping the upstream ``wp_tariff_calculator`` package. The upstream is not
available in this environment, so we implement the equivalent calculation
locally against the same vendored tables. The interface below mirrors the
shape the spec expects (per-FY context manager, ``network_annual_cost``).
"""
from __future__ import annotations

import contextlib
import json
import threading
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import Any, Iterator

import pandas as pd

from .. import ACTIVE_FY_PRICE_LIST

_DATA_ROOT = Path(__file__).parent.parent / "data" / "price_lists"

# The "active FY" is thread-local: parallel batch sites each run a 20-year
# replay that briefly redirects to future FYs (and falls back on
# FileNotFoundError). A module-level global here would let one site's
# future-FY window poison another site's rate lookups mid-flight.
_FY_STATE = threading.local()


def _current_fy() -> str:
    return getattr(_FY_STATE, "fy", ACTIVE_FY_PRICE_LIST)


def fy_dir(fy: str | None = None) -> Path:
    return _DATA_ROOT / (fy or _current_fy())


@contextlib.contextmanager
def use_price_list_fy(fy_end: int) -> Iterator[None]:
    """Context manager redirecting subsequent calculations to a specific FY.

    fy_end=2026 -> directory ``2025-26``. Scoped to the calling thread.
    """
    prev = getattr(_FY_STATE, "fy", None)
    _FY_STATE.fy = f"{fy_end - 1}-{str(fy_end)[-2:]}"
    try:
        yield
    finally:
        if prev is None:
            del _FY_STATE.fy
        else:
            _FY_STATE.fy = prev


def load_tables(fy: str | None = None) -> dict[str, Any]:
    """Return the parsed tables.json for the active (or specified) FY."""
    p = fy_dir(fy) / "tables.json"
    if not p.exists():
        raise FileNotFoundError(
            f"Vendored price list missing: {p}. Run "
            f"`python -m wem_solar_bess_optimiser.data.price_refresh` first."
        )
    return json.loads(p.read_text(encoding="utf-8"))


def tariff_to_table(fy: str | None = None) -> dict[str, str]:
    p = fy_dir(fy) / "tariff_to_table_mapping.json"
    return json.loads(p.read_text(encoding="utf-8"))


@dataclass
class TariffRates:
    """Resolved per-component rates for one tariff (cents per unit)."""

    tariff: str
    table_id: str
    fixed_c_per_day: float | None
    flat_c_per_kwh: float | None
    on_peak_c_per_kwh: float | None
    shoulder_c_per_kwh: float | None
    off_peak_c_per_kwh: float | None
    overnight_c_per_kwh: float | None
    super_off_peak_c_per_kwh: float | None
    demand_c_per_kva_day: float | None
    raw_headers: list[str]
    raw_units: list[str]
    raw_row: list[Any]


def _f(v: Any) -> float | None:
    if v is None:
        return None
    if isinstance(v, str):
        s = v.strip()
        if s in ("", "-", "- ", " - "):
            return None
        try:
            return float(s)
        except ValueError:
            return None
    if isinstance(v, (int, float)):
        return float(v)
    return None


def get_tariff_rates(tariff: str, fy: str | None = None) -> TariffRates:
    """Return the rates for ``tariff`` (e.g. ``"RT5"``) for the active FY.

    For tariffs in Table 8.1 (RT1-RT18), this pulls the named row's fixed +
    energy charges. For RT5 (Table 8.9) we return the first-tier fixed +
    demand rate (since RT5 is a stepped demand tariff). The optimiser uses
    these for back-of-envelope marginal-cost weighting; the per-month
    network cost is computed by :func:`network_annual_cost`.
    """
    tables = load_tables(fy)
    mapping = tariff_to_table(fy)
    if tariff not in mapping:
        raise KeyError(f"Tariff {tariff} not found in vendored price list")
    table_id = mapping[tariff]
    tbl = tables[table_id]
    headers = [str(h or "").lower() for h in tbl["headers"]]
    units = [str(u or "").lower() for u in tbl["units"]]
    # Find the row whose first cell == tariff code (case-insensitive)
    row: list[Any] | None = None
    for r in tbl["rows"]:
        if isinstance(r[0], str) and r[0].strip().upper() == tariff.upper():
            row = r
            break
    if row is None:
        # Table 8.9-8.11 are demand-stepped; pick the first data row of the tariff section.
        row = tbl["rows"][0]

    def _col(name: str) -> float | None:
        for i, h in enumerate(headers):
            if name in h:
                return _f(row[i])
        return None

    def _demand_rate() -> float | None:
        """Find the c/kVA/day (or c/kW/day) rate column.

        Western Power uses several column titles for the same concept:
          * Table 8.2/8.3: ``"Demand charge"``
          * Table 8.6:     ``"Demand On-peak"``
          * Table 8.9/8.10: ``"Demand (in excess of lower threshold)"``
          * Table 8.11:    ``"Demand below 7MVA"`` (zone-specific)
        We accept any header containing ``"demand"`` whose unit is per-kW/kVA
        and that isn't the threshold-label column.
        """
        for i, h in enumerate(headers):
            if "demand" not in h:
                continue
            if "lower to upper" in h:  # threshold-label column in 8.9/8.10
                continue
            unit = units[i] if i < len(units) else ""
            if "kva" in unit or "kw" in unit:
                v = _f(row[i])
                if v is not None:
                    return v
        return None

    def _energy(*names: str) -> float | None:
        """Energy-band rate by header name.

        A literal ``0`` means the band does not apply to this tariff: the
        FY2026-27 price list uses ``0`` where earlier lists used a dash, so we
        normalise ``0`` -> ``None`` to preserve the "not applicable" semantics
        the rest of the calculator relies on (e.g. the flat-vs-TOU routing in
        :func:`network_annual_cost`, which keys off ``flat_c_per_kwh is None``).
        """
        for name in names:
            v = _col(name)
            if v:  # non-zero and non-None
                return v
        return None

    return TariffRates(
        tariff=tariff,
        table_id=table_id,
        fixed_c_per_day=_col("fixed charge") or _col("fixed price"),
        flat_c_per_kwh=_energy("flat energy"),
        on_peak_c_per_kwh=_energy("on-peak energy", "on-peak"),
        shoulder_c_per_kwh=_energy("shoulder energy", "shoulder"),
        off_peak_c_per_kwh=_energy("off-peak energy", "off-peak"),
        overnight_c_per_kwh=_energy("overnight energy", "overnight"),
        super_off_peak_c_per_kwh=_energy("super off-peak", "super-off-peak"),
        demand_c_per_kva_day=_demand_rate(),
        raw_headers=tbl["headers"],
        raw_units=tbl["units"],
        raw_row=row,
    )


# ---- TOU classification --------------------------------------------------
#
# Per-tariff TOU windows live in :mod:`wp_tariff_reference`. The helpers below
# pull a band label for any given timestamp + tariff. Five bands are supported
# (on_peak / shoulder / off_peak / overnight / super_off_peak / anytime).

from . import wp_tariff_reference as _wp


def classify_tou(ts: pd.Timestamp, tariff: str | None = None) -> str:
    """Return the TOU band for ``ts`` under ``tariff``.

    Every supported tariff has an entry in ``wp_tariff_reference.WEEKDAY_TOU``
    and ``WEEKEND_TOU``; an unknown tariff is a coding error rather than a
    case to silently paper over. ``tariff=None`` is preserved for callers
    that want a simple "weekday 15:00–21:00 = on_peak" default (used by a
    handful of diagnostics).
    """
    if tariff is None:
        if ts.dayofweek >= 5:
            return "off_peak"
        if 15 <= ts.hour < 21:
            return "on_peak"
        return "off_peak"
    is_weekend = ts.dayofweek >= 5
    table = _wp.WEEKEND_TOU.get(tariff) if is_weekend else _wp.WEEKDAY_TOU.get(tariff)
    if table is None:
        raise KeyError(
            f"no TOU table for tariff {tariff!r}; add it to "
            f"wp_tariff_reference.{'WEEKEND_TOU' if is_weekend else 'WEEKDAY_TOU'}"
        )
    return table[ts.hour]


# ---- Tiered demand-rate helpers -----------------------------------------


@dataclass
class DemandTier:
    """One row of a kVA-banded demand table (RT5/RT6/RT7/RT8)."""

    lower_kva: float           # inclusive
    upper_kva: float           # exclusive (use math.inf for the top tier)
    fixed_c_per_day: float
    demand_c_per_kva_day: float
    raw_band_label: str        # original "0 to 300" etc.


def _parse_band_label(label: str) -> tuple[float, float]:
    """Parse a 'A to B' band label into (lower, upper) kVA."""
    import math as _m
    txt = str(label).lower()
    if " to " in txt:
        a, b = txt.split(" to ", 1)
        try:
            return float(a.strip()), float(b.strip())
        except ValueError:
            return 0.0, _m.inf
    return 0.0, _m.inf


def get_tariff_tiers(tariff: str, fy: str | None = None) -> list[DemandTier]:
    """Return the kVA-banded tiers for tariffs that use them (RT5/RT6/RT7/RT8).

    For non-tiered tariffs returns a single synthetic tier covering all kVA.
    Headers are sniffed by name so the function works against the existing
    vendored ``tables.json`` without further price-list manipulation.
    """
    import math as _m
    tables = load_tables(fy)
    mapping = tariff_to_table(fy)
    if tariff not in mapping:
        raise KeyError(f"Tariff {tariff} not found in vendored price list")
    table_id = mapping[tariff]
    tbl = tables[table_id]
    headers = [str(h or "").lower() for h in tbl["headers"]]
    units = [str(u or "").lower() for u in tbl["units"]]

    # Column indexes
    def _idx(predicate) -> int | None:
        for i, h in enumerate(headers):
            if predicate(h, units[i] if i < len(units) else ""):
                return i
        return None

    fixed_i = _idx(lambda h, u: "fixed charge" in h)
    band_i = _idx(lambda h, u: "lower to upper" in h)
    demand_i = _idx(lambda h, u: "demand" in h and "lower to upper" not in h
                    and ("kva" in u or "kw" in u))

    if band_i is None or demand_i is None:
        # Non-tiered tariff — find the row matching this tariff code.
        row: list[Any] | None = None
        for r in tbl["rows"]:
            if isinstance(r[0], str) and r[0].strip().upper() == tariff.upper():
                row = r
                break
        if row is None:
            row = tbl["rows"][0]
        return [DemandTier(
            lower_kva=0.0, upper_kva=_m.inf,
            fixed_c_per_day=_f(row[fixed_i]) if fixed_i is not None else 0.0,
            demand_c_per_kva_day=(_f(row[demand_i]) if demand_i is not None else None) or 0.0,
            raw_band_label="all",
        )]

    tiers: list[DemandTier] = []
    for row in tbl["rows"]:
        if row[band_i] is None or str(row[band_i]).strip() in ("", "-"):
            continue
        lower, upper = _parse_band_label(row[band_i])
        tiers.append(DemandTier(
            lower_kva=lower,
            upper_kva=upper if upper > lower else _m.inf,
            fixed_c_per_day=_f(row[fixed_i]) or 0.0,
            demand_c_per_kva_day=_f(row[demand_i]) or 0.0,
            raw_band_label=str(row[band_i]),
        ))
    return tiers or [DemandTier(0.0, _m.inf, 0.0, 0.0, "fallback")]


def pick_demand_tier(tiers: list[DemandTier], peak_kva: float) -> DemandTier:
    """Pick the tier whose [lower, upper) band contains ``peak_kva``."""
    for t in tiers:
        if t.lower_kva <= peak_kva < t.upper_kva:
            return t
    # If peak exceeds the largest tier, fall back to the last tier so the
    # bill keeps computing rather than raising.
    return tiers[-1]


# ---- Demand basis --------------------------------------------------------


def _compute_demand_basis(
    kwh: pd.Series, basis: str, tariff: str, pf: float,
) -> tuple[float, str, float]:
    """Return (peak_demand, unit, off_peak_fraction) for demand + DF calcs.

    ``unit`` is ``"kW"`` or ``"kVA"`` per ``wp_tariff_reference.demand_unit_for``.
    ``pf`` is only used when the unit is ``"kVA"`` — kW-billed tariffs (RT19,
    RT37) skip the kVA conversion entirely so the bill doesn't pick up a
    spurious 1/pf factor.

    For the ``monthly_max`` and ``monthly_on_peak_max`` bases, the returned
    ``peak`` is a DAYS-WEIGHTED average of the per-month peaks rather than a
    plain mean. PDF §5.13b/§5.14b/§5.18b/§5.19b say the demand charge is
    "measured over a billing period which is payable each day" — i.e. the
    bill is ``rate × Σ_m (peak_m × days_in_m)``. With the days-weighted peak,
    the caller's ``rate × peak × total_days`` recovers exactly that sum
    (so non-uniform month lengths no longer introduce a ~1-2% bias).

    The off_peak_fraction is the share of import energy in the tariff's
    'off_peak' bucket (relevant for RT5/RT6 Discount Factor).
    """
    kw = kwh * 2.0
    unit = _wp.demand_unit_for(tariff)
    demand_series = kw if unit == "kW" else (kw / pf)

    def _days_weighted_monthly_peak(series: pd.Series) -> float:
        if series.empty:
            return 0.0
        grouped = series.groupby([series.index.year, series.index.month])
        monthly_peak = grouped.max()
        # ``count`` here is # of 30-min intervals per month; 48 per day.
        monthly_days = grouped.count() / 48.0
        total_days = float(monthly_days.sum())
        if total_days <= 0:
            return 0.0
        return float((monthly_peak * monthly_days).sum() / total_days)

    if basis == "annual_max":
        peak = float(demand_series.max())
    elif basis == "monthly_on_peak_max":
        labels = pd.Series(
            [classify_tou(t, tariff) for t in demand_series.index],
            index=demand_series.index,
        )
        on_peak = demand_series.where(labels == "on_peak", 0.0)
        peak = _days_weighted_monthly_peak(on_peak)
    elif basis == "none":
        peak = 0.0
    else:  # monthly_max
        peak = _days_weighted_monthly_peak(demand_series)
    # Off-peak fraction by TOU label (always uses tariff's TOU table when known)
    labels = pd.Series([classify_tou(t, tariff) for t in kwh.index], index=kwh.index)
    total = float(kwh.sum())
    off_kwh = float(kwh[labels == "off_peak"].sum())
    off_frac = (off_kwh / total) if total > 0 else 0.0
    return peak, unit, off_frac


# ---- Annual cost -------------------------------------------------------------

@dataclass
class NetworkCostBreakdown:
    fy_end: int
    tariff: str
    days: int
    fixed_aud: float
    energy_aud: float
    demand_aud: float
    metering_aud: float
    length_charge_aud: float
    admin_aud: float             # RT7/RT8 only — Table 8.17
    rt8_lv_aud: float            # RT8 only — Table 8.18
    enuc_aud: float              # RT7/RT8 excess network usage — §5.5.2/§5.6.2
    discount_aud: float          # signed: positive number → reduction
    total_aud: float
    peak_demand_used: float
    peak_unit: str               # "kW" or "kVA" — billing unit for the tariff
    tier_band: str
    rates: TariffRates           # legacy first-tier view


def _tou_energy_cost_c(
    kwh: pd.Series, tariff: str,
    on_peak_rate: float, shoulder_rate: float, off_peak_rate: float,
    overnight_rate: float, super_off_peak_rate: float, anytime_rate: float,
) -> float:
    """Compute total energy charge in cents using per-tariff TOU classification."""
    labels = pd.Series([classify_tou(t, tariff) for t in kwh.index], index=kwh.index)
    bands = {
        "on_peak": on_peak_rate,
        "shoulder": shoulder_rate,
        "off_peak": off_peak_rate,
        "overnight": overnight_rate,
        "super_off_peak": super_off_peak_rate,
        "anytime": anytime_rate,
    }
    cents = 0.0
    for band, rate in bands.items():
        if rate is None or rate == 0:
            continue
        cents += float(kwh[labels == band].sum() * rate)
    return cents


def network_annual_cost(
    import_df_for_fy: pd.DataFrame,
    tariff: str,
    fy_end: int,
    cmd_kVA: float | None = None,
    assumed_power_factor: float = 0.9,
    pricing_zone: str | None = None,
    distance_to_substation_km: float = 0.0,
    tni: str | None = None,
) -> tuple[float, NetworkCostBreakdown]:
    """Compute network cost for one FY of 30-min import data.

    Mirrors the workbook calculator's mechanics:
      * Walks the kVA tier ladder for tiered tariffs (RT5/RT6/RT7/RT8) — picks
        the right tier's fixed charge AND uses the tier's marginal demand
        rate against the kVA above the tier's lower threshold.
      * Demand basis per tariff (annual_max / monthly_max / monthly_on_peak_max).
      * Demand billing unit per tariff: most tariffs charge in kVA, but RT19
        and RT37 charge in kW (PDF §5.13b / §5.19b). ``assumed_power_factor``
        only matters for kVA-billed tariffs.
      * Per-tariff 5-band TOU classification (on_peak / shoulder / off_peak /
        overnight / super_off_peak / anytime).
      * Adds a daily metering charge per ``2024 Metering`` (50 MWh threshold).
      * Adds distance-based length charge for RT5/6/7/8 above 1000 kVA.
      * Applies the RT5/RT6 Discount Factor (0.30 × off_peak_fraction with
        linear fade between 1000 and 1500 kVA).

    ``import_df_for_fy`` must have a DatetimeIndex and a ``kWh`` column.
    """
    if "kWh" not in import_df_for_fy.columns:
        raise ValueError("import_df_for_fy must have a 'kWh' column")
    with use_price_list_fy(fy_end):
        rates = get_tariff_rates(tariff)
        tiers = get_tariff_tiers(tariff)

    kwh = import_df_for_fy["kWh"]
    days = max(1, (import_df_for_fy.index.max() - import_df_for_fy.index.min()).days + 1)
    annual_mwh = float(kwh.sum()) / 1000.0

    # ---- Demand basis: derive the peak demand the tariff bills against ----
    basis = _wp.demand_basis_for(tariff)
    peak, peak_unit, off_peak_frac = _compute_demand_basis(
        kwh, basis, tariff, assumed_power_factor,
    )

    # ---- RT7/RT8: chargeable demand = CMD when supplied -----------------
    # PDF §5.5.1, §5.6.1: RT7/RT8 fixed, variable demand, and length charges
    # are always calculated "by the CMD (expressed in kVA)". If measured
    # peak exceeds CMD that excess is captured by ENUC below (§5.5.2/§5.6.2),
    # NOT by inflating the base bill. When cmd_kVA is None (the common
    # BTM-sizing case) we fall back to measured peak with no ENUC, so
    # behaviour for non-CMD sites is unchanged.
    measured_peak_kva = peak  # retained for ENUC; ``peak`` flips to CMD below
    if tariff in {"RT7", "RT8"} and cmd_kVA is not None:
        peak = float(cmd_kVA)

    # ---- Pick tier (tiered tariffs only — non-tiered get the single tier) -
    # The tier bands for RT5/6/7/8 are published in kVA. Those tariffs are
    # always kVA-billed (peak_unit == "kVA"), so passing ``peak`` directly is
    # correct. Non-tiered kW-billed tariffs (RT19/RT37) get the single
    # synthetic tier and the band edges are irrelevant.
    tier = pick_demand_tier(tiers, peak)

    # ---- Fixed charge: tier-level fixed + RT-level metering charge -----
    # Fixed-charge in the tier table already embeds prior-tier accumulation
    # for RT5/RT6; for non-tiered tariffs this is just the daily fixed rate.
    fixed_c = (tier.fixed_c_per_day or 0.0) * days

    # ---- Demand charge -------------------------------------------------
    # ``tier.demand_c_per_kva_day`` is the per-tariff demand rate. Its name
    # carries the kVA legacy but for kW-billed tariffs (RT19/RT37) it holds
    # the c/kW/day rate — same column position in the price-list JSON, just
    # a different denomination. The unit of ``peak`` matches the rate.
    demand_c = 0.0
    if basis != "none" and tier.demand_c_per_kva_day:
        if len(tiers) > 1 and tier.lower_kva > 0.0:
            # Tiered (RT5/RT6/RT7/RT8): variable rate × kVA excess above tier's lower threshold.
            excess = max(0.0, peak - tier.lower_kva)
        else:
            # Non-tiered or first-tier: charge against the full peak demand.
            excess = peak
        demand_c = excess * tier.demand_c_per_kva_day * days

    # ---- Energy charge: per-tariff TOU classification, 5 bands ---------
    flat = rates.flat_c_per_kwh
    on = rates.on_peak_c_per_kwh or 0.0
    sh = rates.shoulder_c_per_kwh or 0.0
    off = rates.off_peak_c_per_kwh or 0.0
    ov = _rate_override(tariff, "overnight_c_per_kwh", rates, default=0.0)
    so = _rate_override(tariff, "super_off_peak_c_per_kwh", rates, default=0.0)
    if flat is not None:
        energy_c = float((kwh * flat).sum())
    else:
        energy_c = _tou_energy_cost_c(
            kwh, tariff,
            on_peak_rate=on, shoulder_rate=sh, off_peak_rate=off,
            overnight_rate=ov, super_off_peak_rate=so, anytime_rate=on or off,
        )

    # ---- Metering charge: per-RT × (≤50 MWh vs >50 MWh band) -----------
    metering_c = _wp.metering_c_per_day(tariff, annual_mwh) * days

    # ---- Length charge: RT5/RT6/RT7/RT8 above 1000 kVA -----------------
    # These four tariffs are always kVA-billed (peak_unit == "kVA"), so
    # ``peak`` is the right kVA value to pass here.
    length_charge_aud = 0.0
    if tariff in {"RT5", "RT6", "RT7", "RT8"} and peak > 1000.0:
        zone = pricing_zone or "Urban"
        length_charge_aud = _wp.demand_length_charge_aud(
            zone, distance_to_substation_km, peak, days=days,
        )

    # ---- Discount Factor for RT5/RT6 (per WP Price List) ---------------
    # PDF §5.3.1(a)/(b) and §5.4.1(a)/(b): both the FIXED metered demand
    # charge and the VARIABLE metered demand charge are multiplied by
    # (1-Discount). §5.3.2 note 1 carves out the demand-length component,
    # so length_charge_aud is correctly left out of the discounted base.
    discount_aud = 0.0
    if tariff in {"RT5", "RT6"}:
        discount_share = _wp.rt5_rt6_discount_share(peak, off_peak_frac)
        discount_aud = ((fixed_c + demand_c) / 100.0) * discount_share

    # ---- RT7/RT8 administration charge (PDF Table 8.17) ----------------
    # Flat daily charge by chargeable-demand tier. The constant existed in
    # wp_tariff_reference but was never billed prior to this commit.
    admin_aud = 0.0
    if tariff in {"RT7", "RT8"}:
        admin_tier = "GE_7000" if peak >= 7000.0 else "LT_7000"
        admin_aud = _wp.RT7_RT8_ADMIN_C_PER_DAY[admin_tier] * days / 100.0

    # ---- RT8 LV component (PDF Table 8.18, §5.6.1c-d) ------------------
    # RT8 connects at LV rather than HV at the zone substation, so a
    # fixed + per-kVA daily LV charge applies on top of the RT7 structure.
    rt8_lv_aud = 0.0
    if tariff == "RT8":
        rt8_lv_aud = (
            _wp.RT8_LV_FIXED_C_PER_DAY * days
            + _wp.RT8_LV_VARIABLE_C_PER_KVA_DAY * peak * days
        ) / 100.0

    # ---- ENUC — Excess network usage charges (PDF §5.5.2 / §5.6.2) -----
    # RT7/RT8 only, and only when cmd_kVA is supplied. ENUC is billed
    # monthly: for each month whose measured peak (PD) exceeds CMD, an
    # additional charge applies equal to ENUM × (PD - CMD) / CMD × the
    # variable network charges for that month. The PDF explicitly excludes
    # metering and admin from the "charges" term. For RT8 the LV component
    # is included; for RT7 it isn't (RT7 has no LV term).
    # Strict reading of the PDF splits charges into Transmission and
    # Distribution components; the codebase only carries a bundled rate so
    # the combined form is mathematically equivalent.
    enuc_aud = 0.0
    if tariff in {"RT7", "RT8"} and cmd_kVA is not None and cmd_kVA > 0:
        enum_factor = _wp.enum_for_tni(tni)
        pf = assumed_power_factor if assumed_power_factor > 0 else 1e-9
        kva = (kwh * 2.0) / pf
        monthly_max = kva.groupby([kva.index.year, kva.index.month]).max()
        intervals_per_month = kwh.groupby(
            [kwh.index.year, kwh.index.month],
        ).count()
        # Per-day variable network charges (already at CMD because the
        # block above billed against CMD when cmd_kVA was supplied).
        variable_aud_per_day = (
            (fixed_c + demand_c) / max(days, 1) / 100.0
            + length_charge_aud / max(days, 1)
        )
        if tariff == "RT8":
            variable_aud_per_day += rt8_lv_aud / max(days, 1)
        for (yr, mo), pd_kva in monthly_max.items():
            if pd_kva > cmd_kVA:
                mo_days = float(intervals_per_month.get((yr, mo), 0)) / 48.0
                mo_charges = variable_aud_per_day * mo_days
                enuc_aud += (
                    enum_factor
                    * (pd_kva - cmd_kVA) / cmd_kVA
                    * mo_charges
                )

    total_aud = (
        (fixed_c + energy_c + demand_c + metering_c) / 100.0
        + length_charge_aud
        + admin_aud
        + rt8_lv_aud
        + enuc_aud
        - discount_aud
    )
    breakdown = NetworkCostBreakdown(
        fy_end=fy_end,
        tariff=tariff,
        days=days,
        fixed_aud=fixed_c / 100.0,
        energy_aud=energy_c / 100.0,
        demand_aud=demand_c / 100.0,
        metering_aud=metering_c / 100.0,
        length_charge_aud=length_charge_aud,
        admin_aud=admin_aud,
        rt8_lv_aud=rt8_lv_aud,
        enuc_aud=enuc_aud,
        discount_aud=discount_aud,
        total_aud=total_aud,
        peak_demand_used=peak,
        peak_unit=peak_unit,
        tier_band=tier.raw_band_label,
        rates=rates,
    )
    return total_aud, breakdown


def _rate_override(tariff: str, attr_name: str, rates: "TariffRates", default: float) -> float:
    """Pull an extended-band rate (overnight / super_off_peak) off ``rates``."""
    v = getattr(rates, attr_name, None)
    return float(v) if v is not None else default


def current_fy_label() -> str:
    """Return the FY-label string for the active price list (e.g. ``2026-27``)."""
    return _current_fy()


def fallback_escalate_rates(rates: TariffRates, years_beyond: int, esc_pct: float = 2.5) -> TariffRates:
    """Apply naive uniform escalation to all numeric rate fields (SPEC §5.1).

    Used when a project life extends beyond the latest vendored price list FY.
    """
    f = (1 + esc_pct / 100.0) ** max(0, years_beyond)

    def s(x: float | None) -> float | None:
        return None if x is None else x * f

    return TariffRates(
        tariff=rates.tariff,
        table_id=rates.table_id,
        fixed_c_per_day=s(rates.fixed_c_per_day),
        flat_c_per_kwh=s(rates.flat_c_per_kwh),
        on_peak_c_per_kwh=s(rates.on_peak_c_per_kwh),
        shoulder_c_per_kwh=s(rates.shoulder_c_per_kwh),
        off_peak_c_per_kwh=s(rates.off_peak_c_per_kwh),
        overnight_c_per_kwh=s(rates.overnight_c_per_kwh),
        super_off_peak_c_per_kwh=s(rates.super_off_peak_c_per_kwh),
        demand_c_per_kva_day=s(rates.demand_c_per_kva_day),
        raw_headers=rates.raw_headers,
        raw_units=rates.raw_units,
        raw_row=rates.raw_row,
    )
