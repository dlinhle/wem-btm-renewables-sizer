"""Unit tests for cheapest-tariff selection."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack.tariff_selection import (
    TARIFF_REGISTRY,
    eligible_tariffs,
    is_eligible,
    select_cheapest_tariff,
    summarise_load,
)
from wem_solar_bess_optimiser.domain.types import SiteStandingData
from wem_solar_bess_optimiser.io.timeseries import (
    load_csv,
    select_most_recent_12_months,
)

ROOT = Path(__file__).parent.parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "factory_500mwh_load.csv"


@pytest.fixture(scope="module")
def factory_load() -> pd.Series:
    df = load_csv(FIXTURE)
    return select_most_recent_12_months(df)["kWh"]


@pytest.fixture
def site_lv() -> SiteStandingData:
    return SiteStandingData(tni="WMUR", voltage="LV", assumed_power_factor=0.95)


def test_residential_codes_always_filtered(factory_load, site_lv):
    """RT1/RT3/RT4 are residential and never appear in the eligible list.

    RT2 is treated as non-residential in WA up to 1500 kVA per the WP
    Price List, so it may appear depending on site size.
    """
    elig = {code for code, _ in eligible_tariffs(site_lv, factory_load)}
    assert {"RT1", "RT3", "RT4"}.isdisjoint(elig)


def test_voltage_gate(factory_load):
    """HV tariffs (RT5/7) are not eligible at an LV site.

    Per PDF §5.3 / §5.4 / Appendix E Table E.1.2: RT5 = HV metered demand,
    RT6 = LV metered demand. Earlier code had these swapped.
    """
    lv = SiteStandingData(tni="WMUR", voltage="LV")
    hv = SiteStandingData(tni="WMUR", voltage="HV")
    elig_lv = {c for c, _ in eligible_tariffs(lv, factory_load)}
    elig_hv = {c for c, _ in eligible_tariffs(hv, factory_load)}
    # RT5 is HV-only.
    assert "RT5" not in elig_lv
    assert "RT5" in elig_hv
    # RT6 is LV-only.
    assert "RT6" in elig_lv
    assert "RT6" not in elig_hv


def test_peak_kva_bands(factory_load, site_lv):
    """At 147 kVA peak on LV, the business auto-pool eligibility envelope is:

      * RT6/RT14 max 1500 kVA → eligible (RT6 is the LV metered-demand tariff)
      * RT5 HV → filtered on voltage
      * RT7/RT8 require min 1000 kVA + zone TNI → filtered
      * RT34/RT36 unbounded LV (kVA-tiered pricing) → eligible
      * RT2 max 1500 kVA → eligible

    Tariffs OUTSIDE the auto-selection pool (RT15-RT22 etc.) are filtered
    either because they're residential (RT15, RT17, RT19, RT21) or not in
    the standard auto-selection set. RT35 and RT37 are the residential
    super-off-peak counterparts of RT34/RT36; both filtered as residential.
    """
    elig = {c for c, _ in eligible_tariffs(site_lv, factory_load)}
    # Outside the auto-selection pool — never eligible regardless of size.
    for code in ("RT15", "RT16", "RT17", "RT18", "RT19", "RT20", "RT21", "RT22",
                 "RT35", "RT37"):
        assert code not in elig, f"{code} should be excluded from business auto-pool"
    # In the auto-pool and meets all envelopes at 147 kVA LV.
    for code in ("RT2", "RT6", "RT14", "RT34", "RT36"):
        assert code in elig, f"{code} should be eligible at 147 kVA"
    # RT5 (HV) must NOT be eligible at this LV site.
    assert "RT5" not in elig


def test_outside_pool_filtered(factory_load, site_lv):
    """RT9/RT10/RT13 etc. aren't in the auto-selection pool and never appear."""
    elig = {c for c, _ in eligible_tariffs(site_lv, factory_load)}
    for code in ("RT9", "RT10", "RT13"):
        assert code not in elig


def test_select_cheapest_picks_lowest(factory_load, site_lv):
    """The chosen tariff is the one with the smallest priced annual cost."""
    res = select_cheapest_tariff(factory_load, site_lv, fy_end=2026)
    priced = [c for c in res.candidates if c.annual_aud is not None]
    assert priced, "at least one tariff must be priced"
    cheapest = min(priced, key=lambda c: c.annual_aud)
    assert res.chosen == cheapest.code


def test_metered_demand_pricing_regression(factory_load, site_lv):
    """Regression: the metered-demand tariff used to come back at only the
    fixed charge (~$773). With the workbook-aligned mechanics (tier ladder
    + annual-peak basis + DF discount + metering), a 147 kVA LV site
    pricing on RT6 (the LV metered-demand tariff per PDF §5.4) should
    land in roughly the $30k–$80k range.
    """
    res = select_cheapest_tariff(factory_load, site_lv, fy_end=2026)
    rt6 = next(c for c in res.candidates if c.code == "RT6")
    assert rt6.annual_aud is not None
    assert 30_000 < rt6.annual_aud < 80_000, f"RT6 priced at {rt6.annual_aud:.0f}"


def test_exclude_demand_tariffs(factory_load, site_lv):
    """exclude_demand_tariffs filters out tariffs with metered/contract demand."""
    inclusive = {c for c, _ in eligible_tariffs(site_lv, factory_load)}
    exclusive = {c for c, _ in eligible_tariffs(site_lv, factory_load, exclude_demand_tariffs=True)}
    # Demand-billed tariffs in the business auto-pool at an LV site must be
    # filtered. RT6 is the LV metered-demand tariff; RT36 is the LV
    # super-off-peak demand tariff. RT37 is the residential counterpart of
    # RT36 (filtered as residential whether or not demand tariffs are
    # excluded).
    for code in ("RT6", "RT36"):
        assert code in inclusive
        assert code not in exclusive
    # The factory peaks at 147 kVA, above the 120 kVA cap for every
    # energy-only non-residential tariff — the selector must report "no
    # match" rather than silently fall back to a demand tariff.
    res = select_cheapest_tariff(
        factory_load, site_lv, fy_end=2026, exclude_demand_tariffs=True,
    )
    if res.chosen:
        # If a tariff is chosen, it must respect the constraint.
        chosen_meta = TARIFF_REGISTRY[res.chosen]
        assert chosen_meta.has_demand_charge is False
        assert chosen_meta.is_residential is False
    else:
        # Otherwise the candidates list must show every demand tariff being
        # filtered out by the exclusion reason.
        excluded = [c for c in res.candidates if c.reason.startswith("demand-billed")]
        assert excluded, "expected at least one tariff filtered by demand-charge rule"


def test_exclude_demand_tariffs_picks_energy_only_for_small_load(site_lv):
    """At a sub-120 kVA peak, the selector picks an energy-only tariff."""
    # Build a small profile: 14 MWh/yr at constant 1.6 kW (peak ~3.2 kW ⇒ ~3.4 kVA).
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(14_000 / len(idx), index=idx)  # uniform; well under 15 MWh/yr cap
    res = select_cheapest_tariff(
        load, site_lv, fy_end=2026, exclude_demand_tariffs=True,
    )
    assert res.chosen, "should pick *some* tariff at this size"
    chosen_meta = TARIFF_REGISTRY[res.chosen]
    assert chosen_meta.has_demand_charge is False
    assert chosen_meta.is_residential is False


def test_summarise_load_basic(factory_load):
    ls = summarise_load(factory_load, power_factor=0.95)
    assert ls.annual_mwh == pytest.approx(500.0, rel=1e-3)
    # Peak should be the max single 30-min × 2.
    assert ls.peak_kw == pytest.approx(2 * factory_load.max(), rel=1e-9)
    assert ls.peak_kva == pytest.approx(ls.peak_kw / 0.95, rel=1e-9)


def test_is_eligible_reason_strings(site_lv):
    """The reason field is human-readable enough to surface in the TUI."""
    # Build a tiny series at a low peak so the HV tariff fails on voltage first.
    idx = pd.date_range("2025-07-01", periods=48, freq="30min")
    load = pd.Series(1.0, index=idx)
    ls = summarise_load(load, 0.95)
    meta = TARIFF_REGISTRY["RT5"]  # HV demand tariff
    ok, reason = is_eligible(meta, site_lv, ls)
    assert not ok
    assert "voltage" in reason.lower()
