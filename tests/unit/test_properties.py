"""Step 17 — hypothesis property tests. SPEC §10.3."""
from __future__ import annotations

import pandas as pd
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from wem_solar_bess_optimiser.bess.dispatch_rule import dispatch_rule
from wem_solar_bess_optimiser.bess.model import soc_bounds
from wem_solar_bess_optimiser.domain.types import BESSConfig


@settings(max_examples=20, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(
    power_kw=st.floats(min_value=1.0, max_value=200.0),
    energy_kwh=st.floats(min_value=10.0, max_value=2000.0),
    rte=st.floats(min_value=0.7, max_value=0.99),
    soc_init=st.floats(min_value=0.0, max_value=1.0),
)
def test_dispatch_rule_never_violates_soc_bounds(power_kw, energy_kwh, rte, soc_init):
    idx = pd.date_range("2025-07-01", periods=96, freq="30min")
    load = pd.Series(5.0, index=idx)
    solar = pd.Series([10.0] * 48 + [0.0] * 48, index=idx)
    cfg = BESSConfig(
        power_kw=power_kw,
        energy_kwh=energy_kwh,
        rte_one_way=rte,
        initial_soc=soc_init,
        soc_min=0.05,
        soc_max=0.95,
    )
    res = dispatch_rule(load, solar, cfg)
    lo, hi = soc_bounds(cfg)
    assert (res.soc_kwh >= lo - 1e-6).all()
    assert (res.soc_kwh <= hi + 1e-6).all()
    assert (res.grid_import_kwh >= -1e-9).all()
    assert (res.charge_kwh >= -1e-9).all()
    assert (res.discharge_kwh >= -1e-9).all()


@settings(max_examples=10, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(power_kw=st.floats(min_value=5.0, max_value=50.0))
def test_no_simultaneous_charge_and_discharge_rule(power_kw):
    idx = pd.date_range("2025-07-01", periods=96, freq="30min")
    load = pd.Series(5.0, index=idx)
    solar = pd.Series([10.0] * 48 + [0.0] * 48, index=idx)
    cfg = BESSConfig(power_kw=power_kw, energy_kwh=power_kw * 4)
    res = dispatch_rule(load, solar, cfg)
    # Rule-based dispatch should never charge and discharge in the same interval.
    both = (res.charge_kwh > 1e-9) & (res.discharge_kwh > 1e-9)
    assert not both.any()
