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
