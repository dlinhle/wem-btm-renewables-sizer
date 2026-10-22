"""Grid charging and network-aware LP dispatch."""
from __future__ import annotations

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
