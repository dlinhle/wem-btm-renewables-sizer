"""Step 6 acceptance — §5.9."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack.stack import (
    compute_cost_stack,
    energy_cost_series,
    lgc_cost_series,
    stc_cost_series,
)
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import SiteStandingData

TEMPLATE = (
    Path(__file__).parent.parent.parent
    / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def _flat_load(months: int = 12, kwh_per_interval: float = 10.0) -> pd.Series:
    idx = pd.date_range("2025-07-01", periods=48 * 30 * months, freq="30min")[: 48 * 365]
    return pd.Series(kwh_per_interval, index=idx, name="kWh")


def test_energy_tou_window_classification():
    inp = load_cost_stack(TEMPLATE)
    load = _flat_load(12, 10.0)
    e = energy_cost_series(load, inp)
    # Peak window: 08:00-22:00 weekdays (WA C&I retail convention).
    # Off-peak everywhere else. See cost_stack_template.yaml.
    peak_rate = 122.1  # $/MWh FY26 (12.21 c/kWh, peak == off-peak)
    off_rate = 122.1
    idx = load.index
    is_peak = (idx.dayofweek < 5) & (idx.hour >= 8) & (idx.hour < 22)
    # FY transitions: idx may span multiple FYs; pick only FY26 intervals.
    fy26 = (idx >= pd.Timestamp("2025-07-01")) & (idx < pd.Timestamp("2026-07-01"))
    peak_kwh = float(load[is_peak & fy26].sum())
    off_kwh = float(load[~is_peak & fy26].sum())
    expected = (peak_kwh * peak_rate + off_kwh * off_rate) / 1000.0
    got = float(e[fy26].sum())
    assert got == pytest.approx(expected, rel=1e-6)


def test_lgc_calendar_year():
    inp = load_cost_stack(TEMPLATE)
    load = _flat_load(12, 10.0)
    lgc = lgc_cost_series(load, inp)
    # CY2025 portion: rate = 16.67% × $6.50 = $1.08355/MWh
    cy25 = load.index.year == 2025
    expected_25 = float(load[cy25].sum()) * 0.1667 * 6.50 / 1000.0
    got_25 = float(lgc[cy25].sum())
    assert got_25 == pytest.approx(expected_25, rel=1e-6)


def test_stc_phaseout():
    inp = load_cost_stack(TEMPLATE)
    # Build a load that spans CY2031 to test phaseout
    idx = pd.date_range("2030-12-01", periods=48 * 90, freq="30min")
    load = pd.Series(10.0, index=idx, name="kWh")
    stc = stc_cost_series(load, inp)
    # 2031 portion should be exactly zero
    cy31 = idx.year == 2031
    assert float(stc[cy31].sum()) == 0.0


def test_dlf_toggle_increases_volumetric_only():
    inp = load_cost_stack(TEMPLATE)
    site = SiteStandingData(tni="WMUR")
    load = _flat_load(12, 5.0)
    res_with = compute_cost_stack(load, site, inp, tariff="RT5", include_network=False)
    # Now flatten DLF to 1.0 for all FYs
    inp2 = inp.model_copy(deep=True)
    inp2.losses.dlf_fy.by_fy_end = {k: 1.0 for k in inp2.losses.dlf_fy.by_fy_end}
    res_no = compute_cost_stack(load, site, inp2, tariff="RT5", include_network=False)
    # Volumetric components scale by the DLF (TLF unchanged between the two runs).
    dlf = inp.losses.dlf_fy.by_fy_end[2026]  # AEMO 2026-27 QRT2 = 1.047
    assert res_with.energy_aud == pytest.approx(res_no.energy_aud * dlf, rel=1e-6)
    assert res_with.lgc_aud == pytest.approx(res_no.lgc_aud * dlf, rel=1e-6)
    # IRCR is NOT loss-uplifted.
    assert res_with.ircr_aud == pytest.approx(res_no.ircr_aud, rel=1e-6)


def test_lgc_doubling_only_changes_lgc():
    inp1 = load_cost_stack(TEMPLATE)
    inp2 = inp1.model_copy(deep=True)
    # Double LGC spot price for 2026 only.
    inp2.lgc.spot_price_cy.by_cy[2026] = inp1.lgc.spot_price_cy.by_cy[2026] * 2
    site = SiteStandingData(tni="WMUR")
    load = _flat_load(12, 10.0)
    r1 = compute_cost_stack(load, site, inp1, tariff="RT5", include_network=False)
    r2 = compute_cost_stack(load, site, inp2, tariff="RT5", include_network=False)
    # LGC for CY2026 portion should double; everything else stable.
    assert r2.lgc_aud > r1.lgc_aud
    assert r2.energy_aud == pytest.approx(r1.energy_aud, rel=1e-9)
    assert r2.stc_aud == pytest.approx(r1.stc_aud, rel=1e-9)


def test_escalation_25_year():
    """Year-on-year escalation at 2.5% beyond YAML's last forecast year."""
    inp = load_cost_stack(TEMPLATE)
    # ESS goes through 2028. FY29 should be FY28 × 1.025.
    from wem_solar_bess_optimiser.utils.intervals import resolve_rate

    r28 = resolve_rate(inp.ess.rate_per_mwh_fy, 2028)
    r29 = resolve_rate(inp.ess.rate_per_mwh_fy, 2029)
    r30 = resolve_rate(inp.ess.rate_per_mwh_fy, 2030)
    assert r29 == pytest.approx(r28 * 1.025, rel=1e-9)
    assert r30 == pytest.approx(r28 * 1.025**2, rel=1e-9)


def test_compute_cost_stack_runs_end_to_end():
    inp = load_cost_stack(TEMPLATE)
    site = SiteStandingData(tni="WMUR")
    load = _flat_load(12, 10.0)
    res = compute_cost_stack(load, site, inp, tariff="RT5", include_network=True)
    assert res.total_aud > 0
    assert res.energy_aud > 0
    assert res.network_aud > 0
    assert "ircr" in res.methodology
