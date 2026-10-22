"""Optional advanced search: differential evolution & coarse Bayesian. SPEC §7.7."""
from __future__ import annotations

from dataclasses import dataclass
from typing import Optional

import numpy as np
import pandas as pd
from scipy.optimize import differential_evolution

from ..domain.types import (
    BESSConfig,
    CostStackInputs,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from .replay import project_life_replay
from .sweep import ConfigFullResult
from .year1 import evaluate_year1


@dataclass
class SearchResult:
    best_config: ConfigFullResult
    n_evals: int


def _evaluate_at(
    solar_kw: float,
    bess_kwh: float,
    opt: OptimiserConfig,
    load: pd.Series,
    solar_profile: pd.Series,
    site: SiteStandingData,
    cost: CostStackInputs,
    finance: FinanceConfig,
    tariff: str,
    project_start: pd.Timestamp,
) -> ConfigFullResult:
    s_kw_eff = max(solar_kw, 0.0001)
    inv_kw_eff = max(s_kw_eff / max(opt.dc_ac_ratio, 1e-9), 0.0001)
    b_eff = max(bess_kwh, 0.0001)
    p_kw_eff = max(b_eff * opt.bess_c_rate, 0.0001)
    solar_cfg = SolarConfig(dc_kw=s_kw_eff, inverter_kw=inv_kw_eff, profile_source="user_csv")
    lp = opt.sizing_dispatch == "lp"
    bess_cfg = BESSConfig(power_kw=p_kw_eff, energy_kwh=b_eff,
                          allow_grid_charge=lp and opt.lp_grid_charge)
    y1 = evaluate_year1(solar_cfg, bess_cfg, load, solar_profile, site, cost, tariff=tariff,
                        dispatch=opt.sizing_dispatch, network_aware=lp and opt.lp_network_signal)
    plr = project_life_replay(y1, site, cost, finance, tariff=tariff, project_start=project_start)
    return ConfigFullResult(
        year1=y1,
        capex_aud=plr.capex_aud,
        opex_by_year=plr.opex_by_year,
        savings_by_year=plr.savings_by_year,
        npv_aud=plr.npv_aud,
        irr=plr.irr,
        payback_years=plr.payback_years,
        network_fy_fallback_years=plr.network_fy_fallback_years,
    )


def lp_search(
    opt: OptimiserConfig,
    load: pd.Series,
    solar_profile: pd.Series,
    site: SiteStandingData,
    cost: CostStackInputs,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    tariff: str,
    maxiter: int = 25,
    seed: int = 42,
) -> SearchResult:
    """Differential-evolution over (solar_kw, bess_kwh). Maximises NPV."""
    n_evals = [0]

    def objective(x):
        n_evals[0] += 1
        cfg = _evaluate_at(
            x[0], x[1], opt, load, solar_profile, site, cost, finance, tariff, project_start
        )
        return -cfg.npv_aud

    bounds = [
        (opt.solar_kw_range[0], opt.solar_kw_range[1]),
        (opt.bess_kwh_range[0], opt.bess_kwh_range[1]),
    ]
    res = differential_evolution(
        objective, bounds, maxiter=maxiter, seed=seed, polish=False, tol=1e-3, popsize=8
    )
    best = _evaluate_at(
        res.x[0], res.x[1], opt, load, solar_profile, site, cost, finance, tariff, project_start
    )
    return SearchResult(best_config=best, n_evals=n_evals[0])


def bayesian_search(
    opt: OptimiserConfig,
    load: pd.Series,
    solar_profile: pd.Series,
    site: SiteStandingData,
    cost: CostStackInputs,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    tariff: str,
    n_calls: int = 25,
    seed: int = 42,
) -> SearchResult:
    """Coarse-grid Bayesian-style search (fallback when scikit-optimize is absent).

    Uses random sampling with replacement, ranking by NPV. Documented as a stub
    placeholder for the full scikit-optimize Bayesian search in SPEC §7.7.
    """
    rng = np.random.default_rng(seed)
    best: ConfigFullResult | None = None
    for _ in range(n_calls):
        s = float(rng.uniform(opt.solar_kw_range[0], opt.solar_kw_range[1]))
        b = float(rng.uniform(opt.bess_kwh_range[0], opt.bess_kwh_range[1]))
        cfg = _evaluate_at(
            s, b, opt, load, solar_profile, site, cost, finance, tariff, project_start
        )
        if best is None or cfg.npv_aud > best.npv_aud:
            best = cfg
    assert best is not None
    return SearchResult(best_config=best, n_evals=n_calls)
