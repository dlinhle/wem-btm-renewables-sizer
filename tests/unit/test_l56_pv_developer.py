"""Unit tests for the curtailment/absorption fix and the developer overlay.

No client data: everything here is synthetic or a small in-memory fixture.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts"


def _load(name: str):
    if name in sys.modules:
        return sys.modules[name]
    sys.path.insert(0, str(SCRIPTS))
    spec = importlib.util.spec_from_file_location(name, SCRIPTS / (name + ".py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


DEVSCRIPT = _load("l56_pv_developer")


# ---------------------------------------------------------------------------
# Engine: curtailment and absorption
# ---------------------------------------------------------------------------

def test_dispatch_result_curtailment_defaults_to_zero():
    """The field is additive: existing constructions must keep working."""
    from wem_solar_bess_optimiser.bess.model import DispatchResult
    idx = pd.date_range("2026-01-01", periods=4, freq="30min")
    z = pd.Series(0.0, index=idx)
    d = DispatchResult(charge_kwh=z, discharge_kwh=z, soc_kwh=z,
                       grid_import_kwh=z, grid_export_kwh=z)
    assert d.curtailed_kwh is None
    assert d.curtailed_or_zero.sum() == 0.0
    assert len(d.curtailed_or_zero) == 4


def test_rule_dispatch_reports_curtailment_when_export_is_blocked():
    """With export disallowed, surplus solar is curtailed and must be counted."""
    from wem_solar_bess_optimiser.bess.dispatch_rule import dispatch_rule
    from wem_solar_bess_optimiser.domain.types import BESSConfig
    idx = pd.date_range("2026-01-01", periods=48, freq="30min")
    load = pd.Series(5.0, index=idx)
    solar = pd.Series(0.0, index=idx)
    solar.iloc[20:28] = 200.0                     # a big midday surplus
    cfg = BESSConfig(power_kw=10.0, energy_kwh=20.0, export_allowed=False)
    res = dispatch_rule(load, solar, cfg, pd.Series(0.1, index=idx))
    assert res.curtailed_kwh is not None
    assert res.curtailed_kwh.sum() > 0.0
    # Energy balance closes.
    bal = (load + res.charge_kwh + res.grid_export_kwh + res.curtailed_kwh
           - solar - res.discharge_kwh - res.grid_import_kwh)
    assert float(bal.abs().max()) < 1e-6


def test_original_load_reconstruction_subtracts_curtailment():
    """The replay reconstructs load from dispatch artefacts; omitting the
    curtailment term inflates it, and that propagates into the PPA volume."""
    from wem_solar_bess_optimiser.optimiser.replay import _original_load_series
    from wem_solar_bess_optimiser.optimiser.year1 import Year1Result
    idx = pd.date_range("2026-01-01", periods=6, freq="30min")
    z = pd.Series(0.0, index=idx)
    load = pd.Series(10.0, index=idx)
    solar = pd.Series(4.0, index=idx)
    curt = pd.Series(1.0, index=idx)
    grid = load - solar + curt          # what the balance implies
    y1 = Year1Result(
        config_id="t", solar=None, bess=None, baseline_cost_year1=0.0,
        with_system_cost_year1=0.0, savings_year1=0.0, network_cost_year1=0.0,
        energy_cost_year1=0.0, lgc_cost_year1=0.0, stc_cost_year1=0.0,
        ircr_cost_year1=0.0, ess_cost_year1=0.0, market_fees_cost_year1=0.0,
        renewable_product_cost_year1=0.0, losses_uplift_year1=0.0,
        bess_charge_kwh=z, bess_discharge_kwh=z, bess_soc_kwh=z,
        solar_ac_kwh=solar, grid_import_kwh=grid, grid_export_kwh=z,
        renewable_penetration_year1=0.0, annual_solar_generation_kwh=0.0,
        annual_solar_self_consumption_kwh=0.0, annual_solar_export_kwh=0.0,
        annual_bess_throughput_kwh=0.0, bess_cycles_year1=0.0,
        monthly_peak_kva_with_system={}, dispatch_strategy="lp", runtime_seconds=0.0,
        curtailed_kwh=curt,
    )
    got = _original_load_series(y1)
    np.testing.assert_allclose(got.to_numpy(), load.to_numpy(), atol=1e-9)
    # Without the curtailment term the reconstruction is high by exactly `curt`.
    y1.curtailed_kwh = None
    np.testing.assert_allclose(
        _original_load_series(y1).to_numpy(), (load + curt).to_numpy(), atol=1e-9)


# ---------------------------------------------------------------------------
# Rooftop rent
# ---------------------------------------------------------------------------

SCALE = {65.0: 59.4, 70.0: 66.1, 75.0: 72.8, 80.0: 79.6,
         85.0: 86.3, 90.0: 93.0, 95.0: 99.7, 100.0: 106.5}


def test_rental_scale_reproduces_its_own_points():
    """Catches a mistyped table entry, and pins the interpolation shape.

    The scale is piecewise-linear, not globally linear: most 5-point segments
    rise 1.34 $/kWp per absorption point, but 75->80 and 95->100 rise 1.36. So
    assert linearity *within* a segment and monotonicity across the table,
    never a single global slope.
    """
    for a, r in SCALE.items():
        assert DEVSCRIPT.rental_rate(SCALE, a) == pytest.approx(r, abs=1e-9)
    xs = sorted(SCALE)
    for lo, hi in zip(xs, xs[1:]):
        mid = DEVSCRIPT.rental_rate(SCALE, (lo + hi) / 2.0)
        assert mid == pytest.approx((SCALE[lo] + SCALE[hi]) / 2.0, abs=1e-9)
    rates = [DEVSCRIPT.rental_rate(SCALE, a) for a in range(65, 101)]
    assert all(b > a for a, b in zip(rates, rates[1:])), "rate must rise with absorption"


def test_rate_clamps_below_the_65pct_floor():
    assert DEVSCRIPT.rental_rate(SCALE, 40.0) == pytest.approx(59.4)
    assert DEVSCRIPT.rental_rate(SCALE, 64.9) == pytest.approx(59.4)
    assert DEVSCRIPT.rental_rate(SCALE, 120.0) == pytest.approx(106.5)


def _cells(a_ref=90.0, a_new=80.0, kwp_ref=465.0, delta=300.0):
    return ({"absorption_pct": a_new, "total_kwp": kwp_ref + delta},
            {"absorption_pct": a_ref, "total_kwp": kwp_ref})


def test_incremental_rent_is_a_difference_of_whole_site_rents():
    cell, ref = _cells()
    got = DEVSCRIPT.incremental_rent(SCALE, cell, ref, ratchet=False)
    want = (DEVSCRIPT.rental_rate(SCALE, 80.0) * 765.0
            - DEVSCRIPT.rental_rate(SCALE, 90.0) * 465.0)
    assert got["delta_rent_year1_aud"] == pytest.approx(want, abs=1e-9)


def test_rent_decomposition_is_exact_and_dilution_is_negative():
    cell, ref = _cells()
    r = DEVSCRIPT.incremental_rent(SCALE, cell, ref, ratchet=False)
    assert (r["naive_rate_x_delta_aud"] + r["rate_dilution_aud"]
            == pytest.approx(r["delta_rent_year1_aud"], abs=1e-9))
    assert r["rate_dilution_aud"] < 0            # absorption fell
    # The naive charge materially overstates what is actually paid.
    assert r["delta_rent_year1_aud"] < r["naive_rate_x_delta_aud"] - 1.0


def test_zero_increment_pays_zero_incremental_rent():
    ref = {"absorption_pct": 90.0, "total_kwp": 465.0}
    r = DEVSCRIPT.incremental_rent(SCALE, dict(ref), ref, ratchet=False)
    assert r["delta_rent_year1_aud"] == pytest.approx(0.0, abs=1e-9)


def test_ratchet_floors_rent_at_the_incumbent_level():
    """Absorption collapses far enough that unratcheted rent would fall."""
    cell, ref = _cells(a_ref=100.0, a_new=40.0, kwp_ref=465.0, delta=50.0)
    plain = DEVSCRIPT.incremental_rent(SCALE, cell, ref, ratchet=False)
    ratch = DEVSCRIPT.incremental_rent(SCALE, cell, ref, ratchet=True)
    assert plain["delta_rent_year1_aud"] < 0.0          # landowner paid less
    assert ratch["delta_rent_year1_aud"] == pytest.approx(0.0, abs=1e-9)
    assert ratch["ratchet_binding"] is True
    assert plain["ratchet_binding"] is False


def test_below_floor_is_flagged_but_not_gated():
    cell, ref = _cells(a_ref=90.0, a_new=60.0)
    r = DEVSCRIPT.incremental_rent(SCALE, cell, ref, ratchet=False)
    assert r["below_absorption_floor"] is True
    assert r["rate_per_kwp"] == pytest.approx(59.4)     # clamped, still priced
    assert r["rent_whole_site_year1_aud"] > 0.0


# ---------------------------------------------------------------------------
# Sweep construction
# ---------------------------------------------------------------------------

def test_extra_increments_merge_sorted_and_unique():
    step, mx, extra = 50.0, 500.0, [380.0, 50.0]
    steps = [step * i for i in range(int(mx / step) + 1)]
    steps = sorted(set(steps) | {float(x) for x in extra})
    assert steps == sorted(set(steps))
    assert 380.0 in steps and steps.count(50.0) == 1
    assert len(steps) == 12
    # 380 must chain off 350, not 300 -- that is what _step_absorption walks.
    assert steps[steps.index(380.0) - 1] == 350.0
    assert steps[steps.index(380.0) + 1] == 400.0


# ---------------------------------------------------------------------------
# End-to-end on a synthetic results.json
# ---------------------------------------------------------------------------

# A plausible cost stack. The additive components sum to `total`; the losses
# uplift is a memo line, already re-split into the volumetric components, and
# must NOT be summed -- `grid_bill_components` asserts exactly that.
_BASE_BREAKDOWN = {
    "energy": 340_000.0, "ircr": 230_000.0, "network": 180_000.0,
    "renewable_product": 16_000.0, "stc": 13_000.0, "market_fees": 9_000.0,
    "ess": 6_000.0, "lgc": 6_000.0, "export_revenue": 0.0,
    "losses_uplift": 22_000.0,          # memo
    "total": 800_000.0,
}


def _scaled_breakdown(k: float) -> dict:
    return {name: (v * k if name != "total" else v * k)
            for name, v in _BASE_BREAKDOWN.items()}


def _fake_cell(delta, absorption, savings, renewable, capex_per_kw=1180.0,
               existing=465.0, n=20):
    total = existing + delta
    return {
        "delta_kw": delta, "total_kwp": total, "tariff_scenario": "RT6",
        "capex_aud": capex_per_kw * total,
        "opex_by_year": [15.0 * total * 1.025 ** y for y in range(n)],
        "savings_year1": savings, "baseline_cost_year1": 800000.0,
        "with_system_cost_year1": 800000.0 - savings,
        "absorption_pct": absorption,
        "absorption_pct_direct_only": absorption - 1.6,
        "solar_generation_mwh": 1.6125 * total,
        "solar_absorbed_mwh": 1.6125 * total * absorption / 100.0,
        "solar_curtailed_mwh": 5.0,
        "baseline_breakdown": dict(_BASE_BREAKDOWN),
        "with_system_breakdown": _scaled_breakdown(
            (_BASE_BREAKDOWN["total"] - savings) / _BASE_BREAKDOWN["total"]),
        "kpi_by_year": {"renewable_supplied_kwh":
                        [renewable * (1 - 0.005) ** y for y in range(n)]},
    }


def test_incremental_cashflow_definitions_and_sunk_cancellation():
    from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML
    from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
    from wem_solar_bess_optimiser.domain.types import FinanceConfig

    ci = load_cost_stack(DEFAULT_COST_STACK_YAML)
    dev = ci.developer.model_copy(
        update={"rooftop_rental_scale_by_absorption_pct": SCALE})
    fin = FinanceConfig(project_life_years=20, capex_bess_per_kwh=0.0)
    ref = _fake_cell(0.0, 91.0, 187000.0, 646_000.0)
    cell = _fake_cell(300.0, 79.0, 243000.0, 830_000.0)

    got = DEVSCRIPT.evaluate_increment(
        cell, ref, dev=dev, finance=fin, project_start=pd.Timestamp("2025-09-01"),
        ppa_price=0.29, scale=SCALE, ratchet=False, discount_rate=0.105, n_years=20)

    # Sunk plant cancels: capex is exactly the incremental kWp.
    assert got["capex_inc_aud"] == pytest.approx(1180.0 * 300.0)
    assert got["capex_per_kw"] == pytest.approx(1180.0)
    # Year 0 is capex + development fee, nothing else.
    assert got["investor_cashflows"][0] == pytest.approx(
        -(got["capex_inc_aud"] + got["dev_fee_aud"]), abs=1e-6)
    # Operating years carry exactly four terms -- proving the sinking fund is
    # zero, i.e. the sunk battery's replacement was excluded.
    for y in range(20):
        want = (got["ppa_revenue_by_year"][y] - got["opex_inc_by_year"][y]
                - got["amc_by_year"][y] - got["rent_by_year"][y])
        assert got["investor_cashflows"][y + 1] == pytest.approx(want, abs=1e-6)
        assert got["equity_cashflows"][y + 1] == pytest.approx(
            got["investor_cashflows"][y + 1] - got["debt_service_cashflows"][y + 1],
            abs=1e-6)
    # AMC is struck on incremental capex, not the whole array.
    assert got["amc_by_year"][0] == pytest.approx(
        got["capex_inc_aud"] * dev.amc_pct_of_capex_per_year / 100.0, rel=1e-9)


def test_customer_tests_agree_in_sign_and_use_the_shipped_breakeven():
    from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML
    from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
    from wem_solar_bess_optimiser.domain.types import FinanceConfig
    from wem_solar_bess_optimiser.optimiser import developer as D

    ci = load_cost_stack(DEFAULT_COST_STACK_YAML)
    dev = ci.developer.model_copy(
        update={"rooftop_rental_scale_by_absorption_pct": SCALE})
    fin = FinanceConfig(project_life_years=20, capex_bess_per_kwh=0.0)
    ref = _fake_cell(0.0, 91.0, 187000.0, 646_000.0)
    cell = _fake_cell(300.0, 79.0, 243000.0, 830_000.0)
    got = DEVSCRIPT.evaluate_increment(
        cell, ref, dev=dev, finance=fin, project_start=pd.Timestamp("2025-09-01"),
        ppa_price=0.29, scale=SCALE, ratchet=False, discount_rate=0.105, n_years=20)
    c = got["customer"]
    d_ren = 830_000.0 - 646_000.0
    assert c["inc_breakeven_ppa_per_kwh"] == pytest.approx(
        D._ppa_max_for_customer_savings(243000.0 - 187000.0, d_ren))
    assert c["inc_net_at_ppa_aud"] == pytest.approx(
        (243000.0 - 187000.0) - 0.29 * d_ren, abs=1e-6)
    # "net >= 0" and "price <= breakeven" must never disagree.
    assert c["inc_passes"] == (0.29 <= c["inc_breakeven_ppa_per_kwh"])


def test_grid_bill_components_reconstruct_the_total_and_flag_the_memo():
    """The losses uplift is already inside the volumetric components.

    Summing it with them double-counts -- on the real site by about $18k on the
    baseline bill -- so it is carried as a memo and the additive lines are
    asserted to reconstruct the bill exactly.
    """
    ref = _fake_cell(0.0, 91.0, 187000.0, 646_000.0)
    cell = _fake_cell(300.0, 79.0, 243000.0, 830_000.0)
    got = DEVSCRIPT.grid_bill_components(cell, ref, 830_000.0 - 646_000.0)

    assert got["losses_uplift"]["is_memo"] is True
    assert got["energy"]["is_memo"] is False
    add = [k for k, v in got.items() if k != "total" and not v["is_memo"]]
    for field in ("baseline_aud", "with_system_aud"):
        assert sum(got[k][field] for k in add) == pytest.approx(
            got["total"][field], abs=1.0)

    # The marginal value per added kWh is the customer's incremental ceiling.
    d_ren = 830_000.0 - 646_000.0
    assert got["total"]["marginal_c_per_kwh"] == pytest.approx(
        -(cell["with_system_cost_year1"] - ref["with_system_cost_year1"]) / d_ren * 100.0,
        rel=1e-9)


def test_grid_bill_components_reject_a_broken_stack():
    """If a component is added to the stack and not accounted for, say so."""
    ref = _fake_cell(0.0, 91.0, 187000.0, 646_000.0)
    cell = _fake_cell(300.0, 79.0, 243000.0, 830_000.0)
    cell["baseline_breakdown"] = dict(cell["baseline_breakdown"])
    cell["baseline_breakdown"]["a_new_levy"] = 50_000.0
    with pytest.raises(AssertionError, match="do not reconstruct"):
        DEVSCRIPT.grid_bill_components(cell, ref, 184_000.0)
