"""Step 12 acceptance — §7.7 (optional)."""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
)
from wem_solar_bess_optimiser.optimiser.search import bayesian_search, lp_search
from wem_solar_bess_optimiser.solar.profile import synthetic_profile

TEMPLATE = (
    Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_bayesian_finds_a_config():
    idx = pd.date_range("2025-07-01", periods=48 * 365, freq="30min")
    load = pd.Series(5.0, index=idx, name="kWh")
    sp = synthetic_profile(idx, annual_kwh_per_kw=1650.0)
    site = SiteStandingData(tni="WMUR")
    cost = load_cost_stack(TEMPLATE)
    fin = FinanceConfig(project_life_years=2)
    opt = OptimiserConfig(
        solar_kw_range=(0, 50, 25),
        bess_kwh_range=(0, 50, 25),
        sizing_dispatch="rule",
    )
    res = bayesian_search(opt, load, sp, site, cost, fin, pd.Timestamp("2025-07-01"), tariff="RT5", n_calls=4, seed=1)
    assert res.n_evals == 4
    assert res.best_config is not None
