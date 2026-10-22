"""Grid charging and network-aware LP dispatch."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.bess.dispatch_lp import dispatch_lp
from wem_solar_bess_optimiser.domain.types import BESSConfig
from wem_solar_bess_optimiser.optimiser.year1 import network_lp_signal


def _day(start="2026-07-01"):
    return pd.date_range(start, periods=48, freq="30min")


def _cfg(grid_charge: bool) -> BESSConfig:
    return BESSConfig(power_kw=20.0, energy_kwh=40.0, soc_min=0.0, soc_max=1.0,
                      rte_one_way=0.9, initial_soc=0.0,
                      allow_grid_charge=grid_charge, export_allowed=False)


def test_grid_charge_arbitrage_only_when_allowed():
    """No solar, a cheap night and a dear evening: the battery should fill from
    the grid when allowed (the spread beats the round-trip loss) and sit idle
    when it is not."""
    idx = _day()
    load = pd.Series(5.0, index=idx)
    solar = pd.Series(0.0, index=idx)
    price = pd.Series(0.10, index=idx)
    price.iloc[0:12] = 0.05
    price.iloc[34:42] = 0.40

    off = dispatch_lp(load, solar, _cfg(False), marginal_price_per_kwh=price)
    on = dispatch_lp(load, solar, _cfg(True), marginal_price_per_kwh=price)

    assert off.charge_kwh.sum() == pytest.approx(0.0, abs=1e-6)
    assert on.charge_kwh.iloc[0:12].sum() > 10.0
    assert on.discharge_kwh.iloc[34:42].sum() > 10.0
    cost = lambda r: float((r.grid_import_kwh * price).sum())  # noqa: E731
    assert cost(on) < cost(off) - 1.0


def test_solar_only_charging_takes_the_surplus_not_the_output():
    """Solar below load all day, a cheap midday and a dear evening: with grid
    charging off, an AC-coupled battery has no surplus to charge from, so it
    stays empty even though the array is producing; DC-coupled, the array can
    charge it directly."""
    idx = _day()
    load = pd.Series(8.0, index=idx)
    solar = pd.Series(0.0, index=idx)
    solar.iloc[18:30] = 5.0
    price = pd.Series(0.10, index=idx)
    price.iloc[18:30] = 0.05
    price.iloc[34:42] = 0.40
    ac = dispatch_lp(load, solar, _cfg(False), marginal_price_per_kwh=price)
    assert ac.charge_kwh.sum() == pytest.approx(0.0, abs=1e-6)
    dc_cfg = BESSConfig(power_kw=20.0, energy_kwh=40.0, soc_min=0.0, soc_max=1.0,
                        rte_one_way=0.9, initial_soc=0.0, allow_grid_charge=False,
                        export_allowed=False, coupling="DC")
    dc = dispatch_lp(load, solar, dc_cfg, marginal_price_per_kwh=price)
    assert dc.charge_kwh.iloc[18:30].sum() > 10.0
    assert (dc.charge_kwh <= solar + 1e-6).all()


def test_demand_term_lowers_the_billed_maximum():
    """A one-interval spike inside the demand period: priced as a demand
    charge, the LP pre-charges and flattens it; unpriced, it has no reason to."""
    idx = _day()
    load = pd.Series(5.0, index=idx)
    load.iloc[36] = 25.0
    solar = pd.Series(0.0, index=idx)
    price = pd.Series(0.10, index=idx)
    groups = np.full(48, -1, dtype=int)
    groups[30:42] = 0
    cost = np.array([5.0])  # $ per kWh-per-half-hour on the period maximum

    plain = dispatch_lp(load, solar, _cfg(True), marginal_price_per_kwh=price)
    demand = dispatch_lp(load, solar, _cfg(True), marginal_price_per_kwh=price,
                         demand_groups=groups, demand_cost_per_kwh=cost)

    assert plain.grid_import_kwh.iloc[30:42].max() == pytest.approx(25.0, abs=1e-6)
    assert demand.grid_import_kwh.iloc[30:42].max() < 15.0 + 1e-6
    # Energy balance still closes in every interval.
    bal = (load + demand.charge_kwh - demand.discharge_kwh - demand.grid_import_kwh
           + demand.grid_export_kwh)
    assert float(bal.abs().max()) < 1e-6


def test_network_signal_rt36():
    """RT36 2026/27: super off-peak 9am-3pm, on-peak 3-9pm every day, demand
    billed on the monthly on-peak maximum at 8.683 c/kVA/day."""
    idx = pd.date_range("2026-07-01", periods=48 * 31, freq="30min")
    energy, groups, costs = network_lp_signal(idx, "RT36", 2027, pf=0.9)
    assert energy.loc["2026-07-01 10:00"] == pytest.approx(0.06289)
    assert energy.loc["2026-07-01 16:00"] == pytest.approx(0.22424)
    assert energy.loc["2026-07-01 07:00"] == pytest.approx(0.11212)
    assert energy.loc["2026-07-01 02:00"] == pytest.approx(0.08625)
    on_peak = (idx.hour >= 15) & (idx.hour < 21)
    assert set(np.unique(groups[on_peak])) == {0}
    assert (groups[~on_peak] == -1).all()
    assert costs[0] == pytest.approx(0.08683 * 31 * 2 / 0.9)


def test_network_signal_flat_tariff_has_no_demand_term():
    idx = _day()
    energy, groups, costs = network_lp_signal(idx, "RT2", 2027, pf=0.9)
    assert energy.nunique() == 1
    assert (groups == -1).all() and len(costs) == 0


def test_tou_labels_match_classify_tou():
    from wem_solar_bess_optimiser.cost_stack import network as nm
    from wem_solar_bess_optimiser.cost_stack import wp_tariff_reference as wp
    from wem_solar_bess_optimiser.optimiser.year1 import _tou_labels
    idx = pd.date_range("2026-07-06", periods=48 * 7, freq="30min")  # Mon..Sun
    for tariff in sorted(set(wp.WEEKDAY_TOU) & set(wp.WEEKEND_TOU)):
        want = [nm.classify_tou(t, tariff) for t in idx]
        assert list(_tou_labels(idx, tariff)) == want, tariff


def test_network_signal_prices_each_fy_off_its_own_list():
    """Without a pinned list, June takes 2025/26 rates and July 2026/27, as the
    cost stack bills them; each month is its own demand period."""
    idx = pd.date_range("2026-06-01", "2026-07-31 23:30", freq="30min")
    energy, groups, costs = network_lp_signal(idx, "RT36", None, pf=0.9)
    pinned, _, pinned_costs = network_lp_signal(idx, "RT36", 2027, pf=0.9)
    jul = idx >= pd.Timestamp("2026-07-01")
    assert np.allclose(energy[jul], pinned[jul])
    assert not np.allclose(energy[~jul], pinned[~jul])
    assert len(costs) == 2
    assert costs[1] == pytest.approx(pinned_costs[1])
    assert costs[0] != pytest.approx(pinned_costs[0])


def test_network_signal_falls_back_past_the_latest_list():
    """A window beyond the vendored lists takes the latest list escalated at
    2.5 %/yr rather than raising."""
    idx = pd.date_range("2029-08-01", periods=48 * 31, freq="30min")
    energy, _, costs = network_lp_signal(idx, "RT36", None, pf=0.9)
    latest, _, latest_costs = network_lp_signal(idx, "RT36", 2027, pf=0.9)
    f = 1.025 ** (2030 - 2027)
    assert np.allclose(energy, latest * f)
    assert costs[0] == pytest.approx(latest_costs[0] * f)


def test_network_signal_cmd_billed_tariff_has_no_demand_term():
    idx = _day()
    load = pd.Series(600.0, index=idx)
    _, groups, costs = network_lp_signal(idx, "RT7", 2027, pf=0.9, baseline_load=load,
                                         cmd_kva=1500.0)
    assert (groups == -1).all() and len(costs) == 0


@pytest.mark.parametrize("dispatch,grid_charge,signal,want_gc,want_net", [
    ("lp", True, True, True, True),
    ("lp", False, True, False, True),
    ("lp", True, False, True, False),
    ("rule", True, True, False, False),
])
def test_sweep_cell_passes_lp_options(monkeypatch, dispatch, grid_charge, signal,
                                      want_gc, want_net):
    """The sweep lets the LP charge from the grid and see the network tariff
    by default; the rule dispatch gets neither."""
    from wem_solar_bess_optimiser.domain.types import (
        FinanceConfig, OptimiserConfig, SiteStandingData)
    from wem_solar_bess_optimiser.optimiser import sweep

    seen = {}

    class _Stop(Exception):
        pass

    def fake_eval(solar, bess, *a, **kw):
        seen["gc"] = bess.allow_grid_charge
        seen["net"] = kw.get("network_aware")
        raise _Stop

    monkeypatch.setattr(sweep, "evaluate_year1", fake_eval)
    opt = OptimiserConfig(sizing_dispatch=dispatch, lp_grid_charge=grid_charge,
                          lp_network_signal=signal)
    with pytest.raises(_Stop):
        sweep._evaluate_cell(
            100.0, 200.0, load=pd.Series(dtype=float), solar_profile=pd.Series(dtype=float),
            site=SiteStandingData(tni="WMUR"), cost_inputs=None, finance=FinanceConfig(), opt=opt,
            project_start=pd.Timestamp("2026-07-01"), tariff="RT36", coupling="AC")
    assert seen == {"gc": want_gc, "net": want_net}


TEMPLATE = (Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser"
            / "data" / "cost_stack_template.yaml")


def _factory_like_load(start: str) -> pd.Series:
    idx = pd.date_range(start, periods=48 * 365, freq="30min")
    h = idx.hour + idx.minute / 60.0
    kw = np.where((idx.dayofweek < 5) & (h >= 7) & (h < 17), 120.0, 30.0)
    kw = kw + 15.0 * np.sin(np.arange(len(idx)) / 97.0)
    return pd.Series(kw / 2.0, index=idx, name="kWh")


def test_lp_redispatches_when_the_cell_switches_tariff(monkeypatch):
    """With the network tariff in the LP's signal, a cell whose residual moves
    to another tariff is dispatched again under that tariff, and the cheaper
    of the two results is kept."""
    from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack
    from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
    from wem_solar_bess_optimiser.domain.types import SiteStandingData, SolarConfig
    from wem_solar_bess_optimiser.optimiser import year1 as y1mod
    from wem_solar_bess_optimiser.solar.profile import synthetic_profile

    load = _factory_like_load("2025-07-01")
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    solar = SolarConfig(dc_kw=60.0, inverter_kw=50.0, profile_source="user_csv")
    bess = BESSConfig(power_kw=50.0, energy_kwh=100.0, allow_grid_charge=True)
    prof = synthetic_profile(load.index, annual_kwh_per_kw=1650.0)

    class _Sel:
        chosen = "RT2"
    monkeypatch.setattr(y1mod, "select_cheapest_tariff", lambda *a, **k: _Sel())
    signals = []
    real_signal = y1mod.network_lp_signal
    monkeypatch.setattr(y1mod, "network_lp_signal",
                        lambda idx, t, *a, **k: signals.append(t) or real_signal(idx, t, *a, **k))
    real_lp = y1mod.dispatch_lp
    runs = []
    monkeypatch.setattr(y1mod, "dispatch_lp", lambda *a, **k: runs.append(real_lp(*a, **k)) or runs[-1])

    res = y1mod.evaluate_year1(solar, bess, load, prof, site, cost, tariff="RT6", dispatch="lp",
                               auto_pick_scenario_tariff=True, network_aware=True)
    assert signals == ["RT6", "RT2"] and len(runs) == 2
    assert res.tariff == "RT2"
    first_on_rt2 = compute_cost_stack(runs[0].grid_import_kwh, site, cost, tariff="RT2",
                                      export_kwh_30min=runs[0].grid_export_kwh).total_aud
    assert res.with_system_cost_year1 <= first_on_rt2 + 1e-6
