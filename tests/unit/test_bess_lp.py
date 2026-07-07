"""Step 9 acceptance — §6.6 full."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.bess.dispatch_lp import dispatch_lp
from wem_solar_bess_optimiser.bess.dispatch_rule import dispatch_rule
from wem_solar_bess_optimiser.domain.types import BESSConfig


def test_zero_bess_matches_rule():
    idx = pd.date_range("2025-07-01", periods=48, freq="30min")
    load = pd.Series(5.0, index=idx)
    solar = pd.Series(2.0, index=idx)
    price = pd.Series(0.1, index=idx)
    cfg = BESSConfig(power_kw=0.0, energy_kwh=0.0001, soc_min=0.0, soc_max=1.0)
    rule = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    lp = dispatch_lp(load, solar, cfg, marginal_price_per_kwh=price)
    # Both should pass through: grid_import = load - solar (positive).
    assert rule.grid_import_kwh.sum() == pytest.approx(48 * 3.0, rel=1e-6)
    assert lp.grid_import_kwh.sum() == pytest.approx(48 * 3.0, abs=1e-4)


def test_lp_one_day_known_optimum():
    """24-interval toy: cheap solar surplus, expensive evening load.
    LP should charge fully during cheap and discharge during expensive.
    """
    idx = pd.date_range("2025-12-15", periods=48, freq="30min")
    # Solar: 10 kWh per interval 09:00-15:00 (12 intervals)
    solar = pd.Series(0.0, index=idx)
    solar.iloc[18:30] = 10.0
    # Load: 5 kWh per interval 17:00-21:00 (8 intervals)
    load = pd.Series(0.0, index=idx)
    load.iloc[34:42] = 5.0
    # Price: high during load window, low elsewhere
    price = pd.Series(0.05, index=idx)
    price.iloc[34:42] = 1.0
    cfg = BESSConfig(
        power_kw=20.0,
        energy_kwh=50.0,
        rte_one_way=0.95,
        soc_min=0.0,
        soc_max=1.0,
        initial_soc=0.0,
        export_allowed=False,
        allow_grid_charge=False,
    )
    res = dispatch_lp(load, solar, cfg, marginal_price_per_kwh=price)
    # Some discharge in the evening
    assert float(res.discharge_kwh.iloc[34:42].sum()) > 0
    # Some charge during solar
    assert float(res.charge_kwh.iloc[18:30].sum()) > 0
    # Grid imports during expensive window should be minimised
    rule = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    lp_cost = float((res.grid_import_kwh * price).sum())
    rule_cost = float((rule.grid_import_kwh * price).sum())
    assert lp_cost <= rule_cost + 1e-6


def test_lp_ircr_incentive_shaves_peak_window():
    """The IRCR sum-of-top-K penalty must make the LP discharge to shave the
    IRCR-setting peak-window imports — even under a flat energy price where
    plain arbitrage gives the battery no reason to cycle."""
    # Two Hot-Season (January) weeks, weekday 17:00–19:00 = 25 kWh spike.
    idx = pd.date_range("2026-01-05", "2026-01-17", freq="30min", inclusive="left")
    mod = idx.hour * 60 + idx.minute
    peak = np.asarray((mod >= 17 * 60) & (mod < 19 * 60) & (idx.dayofweek < 5))
    load = pd.Series(np.where(peak, 25.0, 5.0), index=idx)
    solar = pd.Series(0.0, index=idx)
    price = pd.Series(0.12, index=idx)  # flat — no energy-arbitrage signal
    cfg = BESSConfig(
        power_kw=50.0, energy_kwh=100.0, soc_min=0.0, soc_max=1.0,
        initial_soc=0.0, export_allowed=False, allow_grid_charge=True,
    )

    def top12_median(res):
        gi = res.grid_import_kwh.values[peak]
        return float(np.median(np.sort(gi)[::-1][:12]))

    off = dispatch_lp(load, solar, cfg, marginal_price_per_kwh=price)
    on = dispatch_lp(
        load, solar, cfg, marginal_price_per_kwh=price,
        ircr_price_per_kwh=41.5, ircr_eligible=peak, ircr_top_k=12,
    )
    # Without the incentive the flat price leaves the peaks untouched.
    assert top12_median(off) == pytest.approx(25.0, rel=1e-3)
    # With it, the battery charges off-peak and discharges to shave the peaks.
    assert top12_median(on) < 0.5 * top12_median(off)
    assert float(on.discharge_kwh.sum()) > float(off.discharge_kwh.sum())
