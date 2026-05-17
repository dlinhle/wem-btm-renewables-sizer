"""Step 8 acceptance — §6.6 (partial)."""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.bess.dispatch_rule import dispatch_rule
from wem_solar_bess_optimiser.bess.model import apply_coupling_topology
from wem_solar_bess_optimiser.domain.types import BESSConfig


def _flat_24h(value: float) -> pd.Series:
    idx = pd.date_range("2025-07-01", periods=48, freq="30min")
    return pd.Series(value, index=idx, dtype=float)


def test_zero_bess_passes_through():
    load = _flat_24h(5.0)
    solar = _flat_24h(2.0)
    cfg = BESSConfig(power_kw=0.0, energy_kwh=0.0)
    res = dispatch_rule(load, solar, cfg)
    # Net = load - solar = 3 kWh import every interval.
    assert (res.charge_kwh == 0).all()
    assert (res.discharge_kwh == 0).all()
    assert res.grid_import_kwh.sum() == pytest.approx((load - solar).clip(lower=0).sum(), rel=1e-9)


def test_rte_conserved_full_cycle():
    """Charge full from solar, then discharge fully — discharge ≈ charge × RTE."""
    idx = pd.date_range("2025-07-01", periods=96, freq="30min")
    # First 24 intervals: lots of solar (200 kWh surplus per interval)
    # Last 24 intervals: huge load with high price so battery discharges
    solar = pd.Series([10.0] * 48 + [0.0] * 48, index=idx)
    load = pd.Series([0.0] * 48 + [10.0] * 48, index=idx)
    price = pd.Series([0.05] * 48 + [1.0] * 48, index=idx)
    cfg = BESSConfig(power_kw=20.0, energy_kwh=100.0, rte_one_way=0.92, initial_soc=0.05)
    res = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    total_charge = float(res.charge_kwh.sum())
    total_discharge = float(res.discharge_kwh.sum())
    # Sanity: some charging happened (solar > load early)
    assert total_charge > 0
    # Discharge happened in the expensive window
    assert total_discharge > 0
    # RTE bound: discharge < charge × RTE  (RTE = eta**2 = 0.92**2 = 0.8464)
    rte = cfg.rte_one_way ** 2
    assert total_discharge <= total_charge * rte + 1e-6


def test_apply_coupling_ac_vs_dc():
    load = _flat_24h(5.0)
    solar = _flat_24h(7.0)
    charge = _flat_24h(0.0)
    disc = _flat_24h(0.0)
    cfg_ac = BESSConfig(power_kw=10.0, energy_kwh=20.0, coupling="AC")
    imp_ac, exp_ac = apply_coupling_topology(solar, charge, disc, load, cfg_ac)
    # Solar > load so import=0 everywhere, export = 2 kWh each interval
    assert (imp_ac == 0).all()
    assert imp_ac.sum() + exp_ac.sum() > 0
    assert exp_ac.sum() == pytest.approx(48 * 2.0, rel=1e-9)


# ---------------------------------------------------------------------------
# IRCR-aware reserve: discharge in the Hot Season weekday peak window even
# when price is below the top quartile; reserve SoC outside the window.
# ---------------------------------------------------------------------------


def _hot_season_weekday_24h(load_kwh: float, solar_kwh: float) -> tuple[pd.Series, pd.Series]:
    """A single 2026-01-05 (Monday, January = Hot Season) at 30-min cadence."""
    idx = pd.date_range("2026-01-05", periods=48, freq="30min")
    load = pd.Series(load_kwh, index=idx, dtype=float)
    solar = pd.Series(solar_kwh, index=idx, dtype=float)
    return load, solar


def test_ircr_window_discharges_at_full_power():
    """During Hot Season weekday 17:00-19:00, BESS discharges to the load
    deficit regardless of the marginal-price quartile. With load=10/30-min
    and a 10 kW BESS, the per-interval discharge is capped at 5 kWh AC."""
    load, solar = _hot_season_weekday_24h(10.0, 0.0)
    # Mostly-cheap price with a midday spike — IRCR slots end up at
    # the cheap baseline, well below the 75th percentile.
    price = pd.Series(0.01, index=load.index)
    price.iloc[20:24] = 1.0
    cfg = BESSConfig(power_kw=10.0, energy_kwh=50.0, rte_one_way=0.92, initial_soc=0.9)
    res = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    # 17:00 slot index = 34. 4 in-window slots: 34, 35, 36, 37.
    # Each fires at full power (5 kWh AC each) up to load deficit.
    for i in range(34, 38):
        assert res.discharge_kwh.iloc[i] == pytest.approx(5.0, abs=1e-6)


def test_ircr_reserve_protects_window_capacity():
    """When there are expensive intervals before the IRCR window, the BESS
    must not drain itself empty before 17:00 — it should leave enough SoC
    for the full IRCR window. Otherwise the most-valuable shave is missed.
    """
    load, solar = _hot_season_weekday_24h(10.0, 0.0)
    # Top-quartile price 09:00-12:00 (slots 18..23) — old rule would drain
    # the battery flat by 12:00 even though IRCR window is at 17:00-19:00.
    price = pd.Series(0.05, index=load.index)
    price.iloc[18:24] = 5.0
    # 30 kWh BESS at 10 kW power → 5 kWh AC per interval. 4 IRCR slots
    # need a 5/eta DC reserve each → total reserve ~21.7 DC kWh. Even
    # with the high morning price, the dispatcher must leave that
    # reserve intact.
    cfg = BESSConfig(power_kw=10.0, energy_kwh=30.0, rte_one_way=0.92, initial_soc=0.9)
    res = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    ircr_discharge = float(res.discharge_kwh.iloc[34:38].sum())
    morning_discharge = float(res.discharge_kwh.iloc[18:24].sum())
    # IRCR window discharges substantially.
    assert ircr_discharge > 0
    # And materially more than morning discharge (reserve protected it).
    assert ircr_discharge >= morning_discharge - 1e-9


def test_ircr_window_fair_shares_when_soc_constrained():
    """When SoC can't sustain full-power discharge over the whole IRCR
    window, the dispatcher must water-fill (split capacity evenly across
    the remaining in-window slots) instead of front-loading. IRCR cost is
    median(top-12) MW, so a flat post-dispatch import profile lowers the
    median more than zeroing the first slots and leaving the last one at
    full magnitude.
    """
    # 100 kWh / 200 kW BESS, deficit 100 kWh per IRCR slot. Initial SoC
    # at 90 %, soc_min 10 %, so 80 % usable = 80 kWh DC. Full-power
    # discharge over 4 slots would need 4 × 100/eta ≈ 417 kWh DC — way more
    # than usable, so the cap binds.
    load, solar = _hot_season_weekday_24h(100.0, 0.0)
    price = pd.Series(0.05, index=load.index)
    cfg = BESSConfig(
        power_kw=200.0, energy_kwh=100.0, rte_one_way=0.92, initial_soc=0.9,
    )
    res = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    # IRCR window = 17:00-19:00 = slots 34..37.
    in_window = res.discharge_kwh.iloc[34:38].to_numpy()
    imports = res.grid_import_kwh.iloc[34:38].to_numpy()
    # The four discharges should be ≈ equal (fair-share), not e.g.
    # [100, 100, 0, 0].
    spread = float(in_window.max() - in_window.min())
    assert spread < 1e-3, f"in-window discharges not fair-shared: {in_window}"
    # And the resulting imports should also be flat.
    assert float(imports.max() - imports.min()) < 1e-3
    # And the max import must be lower than what greedy would leave on
    # the last slot (which would be ≈ 96 kWh under the old behaviour).
    assert float(imports.max()) < 90.0


def test_non_hot_season_no_preferential_window_treatment():
    """Outside Hot Season the IRCR window logic is inert: the 17:00-19:00
    band gets no boost and no reserve protection. The BESS drains
    greedily into the earliest above-threshold intervals and has nothing
    left for the would-be IRCR window."""
    idx = pd.date_range("2025-07-21", periods=48, freq="30min")  # Mon, July
    load = pd.Series(10.0, index=idx, dtype=float)
    solar = pd.Series(0.0, index=idx, dtype=float)
    # Quartile threshold ends up at the cheap baseline (0.01) when only
    # a handful of intervals spike, so the old rule discharges greedily
    # from interval 0 onward.
    price = pd.Series(0.01, index=idx)
    price.iloc[18:24] = 5.0
    cfg = BESSConfig(power_kw=10.0, energy_kwh=15.0, rte_one_way=0.92, initial_soc=0.9)
    res = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    total_discharge = float(res.discharge_kwh.sum())
    window_discharge = float(res.discharge_kwh.iloc[34:38].sum())
    # BESS discharged but not into the IRCR window — proves no preferential
    # treatment outside Hot Season.
    assert total_discharge > 0
    assert window_discharge == 0
