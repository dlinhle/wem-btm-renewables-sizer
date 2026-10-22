"""Network charges for a financial year with no vendored price list."""
from __future__ import annotations

from pathlib import Path

import numpy as np
import pandas as pd
import pytest


TEMPLATE = (Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser"
            / "data" / "cost_stack_template.yaml")


def _factory_like_load(start: str) -> pd.Series:
    idx = pd.date_range(start, periods=48 * 365, freq="30min")
    h = idx.hour + idx.minute / 60.0
    kw = np.where((idx.dayofweek < 5) & (h >= 7) & (h < 17), 120.0, 30.0)
    kw = kw + 15.0 * np.sin(np.arange(len(idx)) / 97.0)
    return pd.Series(kw / 2.0, index=idx, name="kWh")


def test_network_fallback_escalates_the_full_tariff_calculation():
    """A financial year with no vendored list is priced on the latest list with
    the tariff's full structure, escalated at 2.5 %/yr, not rebuilt by hand."""
    from wem_solar_bess_optimiser.cost_stack import network as nm
    from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack
    from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
    from wem_solar_bess_optimiser.domain.types import SiteStandingData

    load = _factory_like_load("2028-07-01")  # FY2029, two years past the 2026-27 list
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE, project_start=pd.Timestamp("2028-07-01"))
    for tariff in ("RT6", "RT36", "RT2"):
        res = compute_cost_stack(load, site, cost, tariff=tariff)
        entry = res.methodology["network_per_fy"][0]
        want, _ = nm.network_annual_cost(load.to_frame("kWh"), tariff=tariff, fy_end=2027,
                                         assumed_power_factor=site.assumed_power_factor,
                                         tni=site.tni)
        assert entry["fallback"] and entry["priced_on_fy_end"] == 2027
        assert entry["total_aud"] == pytest.approx(want * 1.025 ** 2), tariff
