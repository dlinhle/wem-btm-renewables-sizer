"""Pick the cheapest Western Power network tariff a load is eligible for.

Only **non-residential** tariffs are considered. Eligibility uses the Western
Power Price List 2025-26 reference-tariff descriptions, plus site context the
caller provides (TNI, voltage, annual MWh, peak kVA). Tariffs whose eligibility
data the caller cannot supply are skipped — never silently chosen.

Public API::

    candidates = eligible_tariffs(site, annual_mwh, peak_kva)
    chosen = select_cheapest_tariff(load_30min, site, fy_end=2026)
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import pandas as pd

from ..domain.types import SiteStandingData
from . import network as network_mod


# ---------------------------------------------------------------------------
# Tariff metadata
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TariffMeta:
    """Eligibility envelope for one Western Power reference tariff.

    Thresholds default to ``None`` ⇒ no constraint on that dimension.
    ``has_demand_charge`` is True when the tariff bills metered or contract
    demand in addition to (or instead of) energy.
    ``auto_selectable`` gates whether the tariff is considered by the
    cheapest-tariff picker. The standard auto-selection pool is
    intentionally narrow (RT2, RT5-RT8, RT14, RT34-RT37); other tariffs
    remain in the registry for explicit selection but are skipped by
    ``select_cheapest_tariff`` even when their other constraints are met.
    """

    code: str
    table_id: str
    is_residential: bool
    voltage: Optional[str] = None  # "LV" | "HV" | None (either)
    min_annual_mwh: Optional[float] = None
    max_annual_mwh: Optional[float] = None
    min_peak_kva: Optional[float] = None
    max_peak_kva: Optional[float] = None
    requires_specific_tni: bool = False  # RT7/RT8 (zone substation)
    has_demand_charge: bool = False
    auto_selectable: bool = False
    notes: str = ""


# Reference: Western Power Price List 2025-26, §8 (Reference tariffs).
# Eligibility envelopes below are the documented bands for the standard
# anonymous-customer use of each reference tariff. They will not match every
# exception in §9 of the upstream price list — flagged tariffs include notes.
TARIFF_REGISTRY: dict[str, TariffMeta] = {
    # ---- Residential — never in the auto-selection pool --------------------
    "RT1":  TariffMeta("RT1",  "Table 8.1", is_residential=True,  voltage="LV",
                       notes="A1 Anytime Energy (residential)"),
    "RT3":  TariffMeta("RT3",  "Table 8.1", is_residential=True,  voltage="LV",
                       notes="A3 Smart Home (residential TOU)"),
    "RT4":  TariffMeta("RT4",  "Table 8.1", is_residential=True,  voltage="LV",
                       has_demand_charge=True,
                       notes="A4 Smart Home + demand (residential)"),

    # ---- Auto-selectable standard pool -------------------------------------
    # The picker only considers tariffs flagged ``auto_selectable=True``;
    # others are kept in the registry for explicit reference / overrides but
    # don't enter the cheapest-tariff search.
    # Eligibility rules below come straight from the Western Power Price List
    # description for each tariff. RT5/RT6/RT34-37 are tiered by kVA in their
    # pricing but the eligibility envelope is wide; the per-kVA tier is
    # applied inside network_annual_cost when the load is costed.
    "RT2":  TariffMeta("RT2",  "Table 8.1", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0,
                       auto_selectable=True,
                       notes="A2 Anytime Energy — non-res up to 1500 kVA "
                             "(flat energy + metering only; no demand component)"),
    "RT14": TariffMeta("RT14", "Table 8.1", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0, auto_selectable=True,
                       notes="A14 — eligible up to 1500 kVA"),
    # RT34/RT36 are the BUSINESS super-off-peak TOU tariffs per Appendix E
    # (A19/A21). Both carry the standard non-residential ≤1500 kVA cap.
    # RT35/RT37 are the RESIDENTIAL counterparts (A18/A20) — moved below
    # alongside the other residential entries.
    "RT34": TariffMeta("RT34", "Table 8.3", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0, auto_selectable=True,
                       notes="A19 super off-peak TOU energy (business) — ≤1500 kVA"),
    "RT36": TariffMeta("RT36", "Table 8.3", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0, has_demand_charge=True, auto_selectable=True,
                       notes="A21 super off-peak TOU + demand (business) — ≤1500 kVA"),
    # RT5/RT6 voltage labels: per PDF §5.3 (RT5 = "High voltage metered
    # demand") and §5.4 ("RT6 ... but for customers connected at low voltage")
    # plus Appendix E Table E.1.2 (A5 = HV Demand Exit, A6 = LV Demand Exit).
    # These were previously flipped (RT5 marked LV, RT6 marked HV), which
    # caused the auto-selector to offer LV sites the HV-priced demand tariff
    # and vice versa.
    "RT5":  TariffMeta("RT5",  "Table 8.9",  is_residential=False, voltage="HV",
                       max_peak_kva=1500.0, has_demand_charge=True,
                       auto_selectable=True,
                       notes="A5 HV demand-stepped — eligible up to 1500 kVA"),
    "RT6":  TariffMeta("RT6",  "Table 8.10", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0, has_demand_charge=True,
                       auto_selectable=True,
                       notes="A6 LV demand-stepped — eligible up to 1500 kVA"),
    "RT7":  TariffMeta("RT7",  "Table 8.11", is_residential=False, voltage="HV",
                       min_peak_kva=1000.0,
                       requires_specific_tni=True, has_demand_charge=True,
                       auto_selectable=True,
                       notes="A7 zone-substation — requires >=1000 kVA"),
    "RT8":  TariffMeta("RT8",  "Table 8.11", is_residential=False, voltage="HV",
                       min_peak_kva=1000.0,
                       requires_specific_tni=True, has_demand_charge=True,
                       auto_selectable=True,
                       notes="A8 zone-substation — requires >=1000 kVA"),

    # ---- Known tariffs NOT in the auto-selection pool ----------------------
    # Kept for explicit user/override reference. They appear in the
    # candidates list with reason="not in standard auto-selection set" so
    # the report can still show why they were skipped.
    # Eligibility envelopes for RT13-RT22 + RT35/RT37 are reconciled against
    # ERA Appendix E and Appendix A Table A.4. Notable corrections:
    #   - The 120 kVA / 500 kVA caps the registry previously carried for
    #     RT15-RT22 are NOT in Appendix E. The actual non-residential cap is
    #     1,500 kVA (same as RT2/RT5/RT6/RT14/RT34/RT36). Residential
    #     services have no kVA cap and are gated only by residential
    #     premises + an "AA4/AA5 effective date" grandfather clause.
    #   - RT15 (C3), RT17 (A12), RT19 (A14), RT21 (A16), RT35 (A18) and
    #     RT37 (A20) are RESIDENTIAL per Appendix E — was previously marked
    #     non-residential, which let them pass the residential filter in
    #     ``is_eligible``. They remain auto_selectable=False so the
    #     auto-pool only considers non-residential business tariffs.
    #   - notes strings now follow the Appendix A Table A.4 mapping
    #     (RT → A-service / C-service) rather than guesses.
    "RT9":  TariffMeta("RT9",  "Table 8.1", is_residential=False, voltage="LV",
                       max_annual_mwh=15.0, notes="A9 streetlighting"),
    "RT10": TariffMeta("RT10", "Table 8.1", is_residential=False, voltage="LV",
                       max_annual_mwh=15.0, notes="A10 unmetered supply"),
    "RT13": TariffMeta("RT13", "Table 8.1", is_residential=True, voltage="LV",
                       notes="C1 anytime energy (residential) bi-directional"),
    "RT15": TariffMeta("RT15", "Table 8.1", is_residential=True, voltage="LV",
                       notes="C3 TOU energy (residential) bi-directional — AA4 grandfather"),
    "RT16": TariffMeta("RT16", "Table 8.1", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0,
                       notes="C4 TOU energy (business) bi-directional — ≤1500 kVA"),
    "RT17": TariffMeta("RT17", "Table 8.1", is_residential=True, voltage="LV",
                       notes="A12 3-part TOU energy (residential) — AA5 grandfather"),
    "RT18": TariffMeta("RT18", "Table 8.1", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0,
                       notes="A13 3-part TOU energy (business) — ≤1500 kVA"),
    "RT19": TariffMeta("RT19", "Table 8.2", is_residential=True, voltage="LV",
                       has_demand_charge=True,
                       notes="A14 3-part TOU demand (residential) — AA5 grandfather"),
    "RT20": TariffMeta("RT20", "Table 8.2", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0, has_demand_charge=True,
                       notes="A15 3-part TOU demand (business) — ≤1500 kVA"),
    "RT21": TariffMeta("RT21", "Table 8.3", is_residential=True, voltage="LV",
                       notes="A16 multi-part TOU energy (residential) — AA5 grandfather"),
    "RT22": TariffMeta("RT22", "Table 8.3", is_residential=False, voltage="LV",
                       max_peak_kva=1500.0,
                       notes="A17 multi-part TOU energy (business) — ≤1500 kVA"),
    # Residential super-off-peak TOU tariffs (A18 / A20) — kept out of the
    # auto-pool by both is_residential=True and auto_selectable=False so the
    # business cheapest-tariff search never picks them.
    "RT35": TariffMeta("RT35", "Table 8.3", is_residential=True, voltage="LV",
                       notes="A18 super off-peak TOU energy (residential)"),
    "RT37": TariffMeta("RT37", "Table 8.3", is_residential=True, voltage="LV",
                       has_demand_charge=True,
                       notes="A20 super off-peak TOU + demand (residential)"),
    # RT38, RT39, RT40, RT41 — specialised utilisation / capacity-declared
    # bands. Skipped because eligibility depends on negotiated capacity
    # which we can't infer from a load profile.
}

RESIDENTIAL_CODES = frozenset(c for c, m in TARIFF_REGISTRY.items() if m.is_residential)
NON_RESIDENTIAL_CODES = frozenset(c for c, m in TARIFF_REGISTRY.items() if not m.is_residential)


# ---------------------------------------------------------------------------
# Load summary
# ---------------------------------------------------------------------------


@dataclass
class LoadSummary:
    annual_mwh: float
    peak_kva: float
    peak_kw: float


def summarise_load(load_kwh_30min: pd.Series, power_factor: float = 0.9) -> LoadSummary:
    """Year totals + peak demand needed for eligibility checks."""
    if load_kwh_30min.empty:
        return LoadSummary(0.0, 0.0, 0.0)
    annual_kwh = float(load_kwh_30min.sum())
    peak_kw = float(load_kwh_30min.max()) * 2.0  # 30-min energy → average kW
    peak_kva = peak_kw / max(power_factor, 1e-6)
    return LoadSummary(annual_mwh=annual_kwh / 1000.0, peak_kva=peak_kva, peak_kw=peak_kw)


# ---------------------------------------------------------------------------
# Eligibility logic
# ---------------------------------------------------------------------------


# RT5/RT6 are the "metered demand" reference tariffs. Their daily fixed
# charge steps with the *rolling 12-month* maximum half-hourly kVA, so they
# are very sensitive to the shape of the peak. When the input load is a
# forecast or synthetic profile (rather than real interval metering), the
# peak can be unrepresentative and these tariffs can look artificially cheap
# or expensive. Users may opt out via ``include_rt5_rt6=False``.
METERED_DEMAND_TARIFFS = frozenset({"RT5", "RT6"})


def is_eligible(
    meta: TariffMeta,
    site: SiteStandingData,
    ls: LoadSummary,
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
) -> tuple[bool, str]:
    """Return ``(eligible, reason)``.

    ``reason`` is the disqualifier when ``eligible is False``, else a short OK message.

    When ``exclude_demand_tariffs`` is True, tariffs that bill metered or
    contract demand are also excluded — useful when the user wants a simple
    energy-only bill structure.

    When ``include_rt5_rt6`` is False, the metered demand tariffs RT5 and RT6
    are excluded — recommended when the load is forecast or synthesised
    (rather than real metering) because the rolling-12-month peak that drives
    the RT5/RT6 daily fixed charge is unreliable in that case.
    """
    if meta.is_residential:
        return False, "residential"
    if not meta.auto_selectable:
        return False, "not in standard auto-selection set"
    if exclude_demand_tariffs and meta.has_demand_charge:
        return False, "demand-billed (excluded by request)"
    if not include_rt5_rt6 and meta.code in METERED_DEMAND_TARIFFS:
        return False, "metered demand tariff (excluded — load is forecast/synthetic)"
    if meta.voltage and meta.voltage != site.voltage:
        return False, f"requires voltage={meta.voltage}, site is {site.voltage}"
    if meta.requires_specific_tni:
        # Caller must explicitly choose RT7/RT8; auto-selection doesn't.
        return False, "requires zone-specific TNI confirmation"
    if meta.min_annual_mwh is not None and ls.annual_mwh < meta.min_annual_mwh:
        return False, f"annual {ls.annual_mwh:.1f} MWh below min {meta.min_annual_mwh}"
    if meta.max_annual_mwh is not None and ls.annual_mwh > meta.max_annual_mwh:
        return False, f"annual {ls.annual_mwh:.1f} MWh exceeds max {meta.max_annual_mwh}"
    if meta.min_peak_kva is not None and ls.peak_kva < meta.min_peak_kva:
        return False, f"peak {ls.peak_kva:.0f} kVA below min {meta.min_peak_kva}"
    if meta.max_peak_kva is not None and ls.peak_kva > meta.max_peak_kva:
        return False, f"peak {ls.peak_kva:.0f} kVA exceeds max {meta.max_peak_kva}"
    return True, "ok"


def eligible_tariffs(
    site: SiteStandingData,
    load_kwh_30min: pd.Series,
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
) -> list[tuple[str, str]]:
    """Return ``[(tariff_code, ok_reason), ...]`` for tariffs the site qualifies for."""
    ls = summarise_load(load_kwh_30min, site.assumed_power_factor)
    out: list[tuple[str, str]] = []
    for code, meta in TARIFF_REGISTRY.items():
        ok, reason = is_eligible(
            meta, site, ls, exclude_demand_tariffs, include_rt5_rt6,
        )
        if ok:
            out.append((code, reason))
    return out


# ---------------------------------------------------------------------------
# Cheapest-tariff search
# ---------------------------------------------------------------------------


@dataclass
class TariffSelectionResult:
    chosen: str
    candidates: list["TariffSelectionResult.Candidate"]
    load_summary: LoadSummary
    fy_end: int
    include_rt5_rt6: bool = True
    exclude_demand_tariffs: bool = False

    @dataclass
    class Candidate:
        code: str
        eligible: bool
        reason: str
        annual_aud: Optional[float]


def select_cheapest_tariff(
    load_kwh_30min: pd.Series,
    site: SiteStandingData,
    fy_end: int,
    fallback: str = "RT36",
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
) -> TariffSelectionResult:
    """Compute the network annual cost for every eligible non-residential tariff
    and return the cheapest.

    Tariffs that aren't eligible (or fail to cost out for missing data) are
    retained in ``candidates`` with ``annual_aud=None`` so the caller can show
    the user *why* a tariff was skipped. Setting ``exclude_demand_tariffs=True``
    filters out tariffs that bill metered or contract demand. Setting
    ``include_rt5_rt6=False`` excludes the RT5/RT6 metered demand tariffs —
    recommended when the load is forecast or synthetic.
    """
    ls = summarise_load(load_kwh_30min, site.assumed_power_factor)
    df = load_kwh_30min.to_frame(name="kWh")
    candidates: list[TariffSelectionResult.Candidate] = []
    for code, meta in TARIFF_REGISTRY.items():
        ok, reason = is_eligible(
            meta, site, ls, exclude_demand_tariffs, include_rt5_rt6,
        )
        if not ok:
            candidates.append(
                TariffSelectionResult.Candidate(code, False, reason, None)
            )
            continue
        from . import wp_tariff_reference as _wp
        pricing_zone = _wp.pricing_zone_for_tni(site.tni or "WMUR")
        try:
            total, _bd = network_mod.network_annual_cost(
                df, tariff=code, fy_end=fy_end,
                cmd_kVA=site.cmd_kVA,
                assumed_power_factor=site.assumed_power_factor,
                pricing_zone=pricing_zone,
                distance_to_substation_km=site.distance_to_substation_km or 0.0,
                tni=site.tni,
            )
        except FileNotFoundError:
            try:
                from .. import ACTIVE_FY_PRICE_LIST
                latest_fy = int(ACTIVE_FY_PRICE_LIST.split("-")[0]) + 1
                total, _bd = network_mod.network_annual_cost(
                    df, tariff=code, fy_end=latest_fy,
                    cmd_kVA=site.cmd_kVA,
                    assumed_power_factor=site.assumed_power_factor,
                    pricing_zone=pricing_zone,
                    distance_to_substation_km=site.distance_to_substation_km or 0.0,
                    tni=site.tni,
                )
            except Exception as exc2:  # noqa: BLE001
                candidates.append(
                    TariffSelectionResult.Candidate(
                        code, False, f"cost calc failed: {exc2}", None,
                    )
                )
                continue
        except Exception as exc:  # noqa: BLE001
            candidates.append(
                TariffSelectionResult.Candidate(code, False, f"cost calc failed: {exc}", None)
            )
            continue
        candidates.append(
            TariffSelectionResult.Candidate(code, True, reason, total)
        )

    priced = [c for c in candidates if c.annual_aud is not None]
    if not priced:
        # No tariff matched all constraints. Don't silently pick a fallback that
        # may violate the caller's intent (e.g. exclude_demand_tariffs=True);
        # signal with an empty `chosen` so the caller can surface the gap.
        chosen = "" if exclude_demand_tariffs else fallback
    else:
        chosen = min(priced, key=lambda c: c.annual_aud).code
    return TariffSelectionResult(
        chosen=chosen, candidates=candidates, load_summary=ls, fy_end=fy_end,
        include_rt5_rt6=include_rt5_rt6,
        exclude_demand_tariffs=exclude_demand_tariffs,
    )
