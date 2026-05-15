"""Scenario sweep over solar × BESS. SPEC §7.4."""
from __future__ import annotations

import os
import time
from concurrent.futures import ProcessPoolExecutor, as_completed
from dataclasses import dataclass, field
from typing import Callable, Optional

import numpy as np
import pandas as pd

from ..domain.types import (
    BESSConfig,
    CostStackInputs,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from .developer import DeveloperAnalysis, compute_developer_analysis
from .replay import ProjectLifeResult, project_life_replay
from .year1 import Year1Result, evaluate_year1


@dataclass
class ConfigFullResult:
    year1: Year1Result
    capex_aud: float
    opex_by_year: list[float]
    savings_by_year: list[float]
    npv_aud: float
    irr: Optional[float]
    payback_years: Optional[float]
    network_fy_fallback_years: list[int]
    annual_kpi_by_year: list = field(default_factory=list)
    capex_breakdown: dict = field(default_factory=dict)
    cashflows: list[float] = field(default_factory=list)
    # Developer-financial overlay (stage 2). Computed only for configs with
    # positive self-funded NPV and when a DeveloperConfig is supplied.
    developer: Optional["DeveloperAnalysis"] = None


@dataclass
class SweepResult:
    configs: list[ConfigFullResult]
    grid_solar_kw: list[float]
    grid_bess_kwh: list[float]
    metric_grids: dict[str, np.ndarray]
    best_by_objective: ConfigFullResult | None
    pareto_front: list[ConfigFullResult]
    year1_load: pd.Series | None = None
    # Populated by API/CLI callers — captured here so the report exporter can
    # render the "other tariffs" table without re-running the selector.
    tariff_selection: object | None = None


def _arange_inclusive(a: float, b: float, step: float) -> np.ndarray:
    if step <= 0:
        raise ValueError("step must be > 0")
    n = int(np.floor((b - a) / step + 1e-9)) + 1
    return a + np.arange(n) * step


# Per-cell evaluation lives at module top level so it can be pickled to worker
# processes when `workers > 1`. The inputs that don't vary across cells (load,
# solar profile, site, costs, finance, optimiser, project_start, tariff,
# coupling) are pushed to each worker once via `_init_worker` and looked up out
# of `_WORKER_CTX` rather than re-pickled for every (s_kw, b_kwh) cell.
_WORKER_CTX: dict | None = None


def _init_worker(
    load: pd.Series,
    solar_profile: pd.Series,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    finance: FinanceConfig,
    opt: OptimiserConfig,
    project_start: pd.Timestamp,
    tariff: str,
    coupling: str,
) -> None:
    global _WORKER_CTX
    _WORKER_CTX = {
        "load": load,
        "solar_profile": solar_profile,
        "site": site,
        "cost_inputs": cost_inputs,
        "finance": finance,
        "opt": opt,
        "project_start": project_start,
        "tariff": tariff,
        "coupling": coupling,
    }


def _evaluate_cell(
    s_kw: float,
    b_kwh: float,
    *,
    load: pd.Series,
    solar_profile: pd.Series,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    finance: FinanceConfig,
    opt: OptimiserConfig,
    project_start: pd.Timestamp,
    tariff: str,
    coupling: str,
) -> ConfigFullResult:
    """Evaluate one (solar_kw, bess_kwh) cell. Identical math to the original loop body."""
    s_kw_eff = max(s_kw, 0.0001)
    inv_kw = s_kw_eff / max(opt.dc_ac_ratio, 1e-9)
    inv_kw_eff = max(inv_kw, 0.0001)
    solar_cfg = SolarConfig(
        dc_kw=s_kw_eff,
        inverter_kw=inv_kw_eff,
        profile_source="user_csv",
        coupling=coupling,
    )
    if opt.bess_power_strategy == "fixed_c_rate":
        p_kw = b_kwh * opt.bess_c_rate
    elif opt.bess_power_strategy == "fixed_kw":
        p_kw = opt.bess_kw_range[0] if opt.bess_kw_range else b_kwh * 0.5
    else:
        p_kw = b_kwh * 0.5
    p_kw_eff = max(p_kw, 0.0001)
    b_kwh_eff = max(b_kwh, 0.0001)
    bess_cfg = BESSConfig(
        power_kw=p_kw_eff, energy_kwh=b_kwh_eff, coupling=coupling,
    )
    y1 = evaluate_year1(
        solar_cfg, bess_cfg, load, solar_profile,
        site, cost_inputs, tariff=tariff,
        dispatch=opt.sizing_dispatch,
        config_id=f"s{s_kw:.0f}_b{b_kwh:.0f}",
    )
    plr = project_life_replay(
        y1, site, cost_inputs, finance, tariff=tariff, project_start=project_start
    )
    return ConfigFullResult(
        year1=y1,
        capex_aud=plr.capex_aud,
        opex_by_year=plr.opex_by_year,
        savings_by_year=plr.savings_by_year,
        npv_aud=plr.npv_aud,
        irr=plr.irr,
        payback_years=plr.payback_years,
        network_fy_fallback_years=plr.network_fy_fallback_years,
        annual_kpi_by_year=plr.annual_kpi_by_year,
        capex_breakdown=plr.capex_breakdown,
        cashflows=plr.cashflows,
    )


def _evaluate_cell_worker(args: tuple[float, float]) -> ConfigFullResult:
    """Thin pool entrypoint — reads shared inputs from the worker-local context."""
    s_kw, b_kwh = args
    ctx = _WORKER_CTX
    assert ctx is not None, "_init_worker must run before _evaluate_cell_worker"
    return _evaluate_cell(s_kw, b_kwh, **ctx)


def run_sweep(
    opt: OptimiserConfig,
    year1_load: pd.Series,
    year1_solar_profile: pd.Series,
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    finance: FinanceConfig,
    project_start: pd.Timestamp,
    tariff: str,
    coupling: str = "AC",
    workers: int = 1,
    progress: Optional[Callable[[str, str], None]] = None,
) -> SweepResult:
    """Run the (solar × BESS) sweep.

    ``progress`` is an optional callable invoked as ``progress(stage, msg)``.
    Wire this from the batch CLI / single-NMI CLI to get per-cell completion
    logging on long sweeps (e.g. ``[sweep] 24/121 cells done (20%)``).
    """
    solar_grid = _arange_inclusive(*opt.solar_kw_range).tolist()
    bess_grid = _arange_inclusive(*opt.bess_kwh_range).tolist()
    cells: list[tuple[float, float]] = [
        (s_kw, b_kwh) for s_kw in solar_grid for b_kwh in bess_grid
    ]
    n_workers = max(1, int(workers))
    if n_workers > len(cells):
        n_workers = max(1, len(cells))
    total = len(cells)
    log_every = max(1, total // 20)  # ~5% granularity, at most 20 progress lines
    t0 = time.monotonic()

    def _emit(done: int) -> None:
        if not progress or total == 0:
            return
        if done == total or done % log_every == 0 or done == 1:
            elapsed = time.monotonic() - t0
            rate = done / elapsed if elapsed > 0 else 0.0
            eta = (total - done) / rate if rate > 0 else 0.0
            progress(
                "sweep",
                f"{done}/{total} cells ({100.0 * done / total:.0f}%) — "
                f"{elapsed:.0f}s elapsed, ~{eta:.0f}s remaining",
            )

    if progress:
        progress("sweep", f"starting: {total} cells, {n_workers} worker(s), tariff={tariff}")
    if n_workers <= 1:
        configs: list[ConfigFullResult] = []
        for s_kw, b_kwh in cells:
            configs.append(_evaluate_cell(
                s_kw, b_kwh,
                load=year1_load, solar_profile=year1_solar_profile,
                site=site, cost_inputs=cost_inputs, finance=finance,
                opt=opt, project_start=project_start, tariff=tariff,
                coupling=coupling,
            ))
            _emit(len(configs))
    else:
        # Parallel branch: use as_completed so progress reflects real-time
        # completions rather than in-order map yielding. Preserve original
        # cell ordering when assembling the final list (other code keys grid
        # positions off list index).
        with ProcessPoolExecutor(
            max_workers=n_workers,
            initializer=_init_worker,
            initargs=(
                year1_load, year1_solar_profile, site, cost_inputs, finance,
                opt, project_start, tariff, coupling,
            ),
        ) as ex:
            futures = {ex.submit(_evaluate_cell_worker, cell): idx
                       for idx, cell in enumerate(cells)}
            configs_by_idx: dict[int, ConfigFullResult] = {}
            done_count = 0
            for fut in as_completed(futures):
                idx = futures[fut]
                configs_by_idx[idx] = fut.result()
                done_count += 1
                _emit(done_count)
            configs = [configs_by_idx[i] for i in range(total)]
    if progress:
        progress(
            "sweep",
            f"complete: {total} cells in {time.monotonic() - t0:.1f}s — running stage-2 + metrics",
        )
    # Metric grids
    n_s, n_b = len(solar_grid), len(bess_grid)
    def _grid(extractor) -> np.ndarray:
        a = np.full((n_s, n_b), np.nan)
        for k, cfg in enumerate(configs):
            i, j = divmod(k, n_b)
            v = extractor(cfg)
            a[i, j] = v if v is not None else np.nan
        return a

    metric_grids = {
        "npv": _grid(lambda c: c.npv_aud),
        "irr": _grid(lambda c: c.irr),
        "payback_years": _grid(lambda c: c.payback_years),
        "renewable_penetration_year1": _grid(lambda c: c.year1.renewable_penetration_year1),
        "savings_year1": _grid(lambda c: c.year1.savings_year1),
        "savings_lifetime": _grid(lambda c: sum(c.savings_by_year)),
        "capex": _grid(lambda c: c.capex_aud),
    }
    # Best by objective
    if opt.objective == "max_npv_savings":
        best = max(configs, key=lambda c: c.npv_aud or -1e18)
    else:
        eligible = [c for c in configs if (c.irr is not None and c.irr >= opt.min_irr_for_renewable_obj)]
        if eligible:
            best = max(eligible, key=lambda c: c.year1.renewable_penetration_year1)
        else:
            best = max(configs, key=lambda c: c.irr if c.irr is not None else -1e18)
    # Pareto front (NPV vs renewable %)
    pareto: list[ConfigFullResult] = []
    sorted_c = sorted(configs, key=lambda c: c.npv_aud, reverse=True)
    best_rp = -1.0
    for c in sorted_c:
        if c.year1.renewable_penetration_year1 > best_rp:
            pareto.append(c)
            best_rp = c.year1.renewable_penetration_year1
    # Stage-2 developer overlay: only for configs that (a) have positive
    # self-funded NPV and (b) actually have a non-degenerate system. The
    # sweep clamps zero-cells to 0.0001 kW/kWh for divide-by-zero safety,
    # but those are no-system baselines — a PPA price on ~0 renewable kWh
    # is meaningless. Threshold matches `compute_capex_year0`'s
    # ``has_real_system`` check (1 kW / 1 kWh).
    dev_cfg = cost_inputs.developer
    if dev_cfg is not None and dev_cfg.enabled:
        eligible = [
            c for c in configs
            if c.npv_aud > 0.0 and (c.year1.solar.dc_kw >= 1.0 or c.year1.bess.energy_kwh >= 1.0)
        ]
        if progress:
            progress("stage2", f"computing developer overlay on {len(eligible)} positive-NPV configs")
        t_s2 = time.monotonic()
        for c in eligible:
            c.developer = compute_developer_analysis(c, project_start, dev_cfg, finance)
        if progress:
            progress("stage2", f"complete in {time.monotonic() - t_s2:.1f}s")
    return SweepResult(
        configs=configs,
        grid_solar_kw=solar_grid,
        grid_bess_kwh=bess_grid,
        metric_grids=metric_grids,
        best_by_objective=best,
        pareto_front=pareto,
        year1_load=year1_load,
    )
