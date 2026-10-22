"""High-level Python API.

This module exposes a small, stable surface intended for both human callers
and AI agents wrapping the package as a tool. Internal modules can be rewired;
this surface should change only with deprecation cycles.

Functions return plain dataclasses (or dicts when used from
:mod:`wem_solar_bess_optimiser.cli`) so they serialise cleanly to JSON.
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal, Optional

import pandas as pd

from .cost_stack.stack import compute_cost_stack as _compute_cost_stack
from .cost_stack.tariff_selection import (
    TariffSelectionResult,
    select_cheapest_tariff as _select_cheapest_tariff,
    summarise_load,
)
from .cost_stack.yaml_loader import load_cost_stack
from .domain.types import (
    BESSConfig,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from .io.exporters import (
    build_assumptions_block as _build_assumptions_block,
    export_bundle as _export_bundle,
)
from .io.nem12 import net_from_nmi, parse_nem12
from .io.timeseries import check_coverage, load_csv as _load_csv, select_most_recent_12_months
from .optimiser.finance import default_stc_install_date
from .optimiser.sweep import run_sweep as _run_sweep
from .optimiser.year1 import evaluate_year1 as _evaluate_year1
from .solar.profile import (
    helioscope_profile,
    list_helioscope_azimuths,
    list_user_solar_profiles,
    synthetic_profile,
    user_solar_profile,
)
from .utils.calendar_map import build_calendar_map
from .utils.intervals import fy_end_for


# ---------------------------------------------------------------------------
# Sweep-range auto-suggestion
# ---------------------------------------------------------------------------


def suggest_sweep_ranges(
    load: pd.Series,
    step_kw: float = 50.0,
    bess_hours_at_peak: float = 2.0,
    abs_max_kw: float = 2000.0,
    abs_max_bess_kwh: float = 4000.0,
) -> tuple[tuple[float, float, float], tuple[float, float, float], dict[str, float]]:
    """Suggest (solar_kw_range, bess_kwh_range, diagnostics) for a load profile.

    Heuristic — small enough to be transparent, large enough to cover the
    economically interesting sizes for behind-the-meter solar+BESS:

    * **Solar** max ≈ the site's 30-min peak demand (kW). Sizes above peak
      mostly export at the low FiT and rarely improve NPV, so the upper
      bound is set at peak and rounded up to the next ``step_kw``.
    * **BESS** energy max ≈ ``bess_hours_at_peak`` × peak. Two hours captures
      the bulk of evening-peak shifting opportunities without producing a
      grid of unhelpful oversized configs.

    The lower bound is always 0 so the baseline (no-system) config is
    included for NPV reference. Returns the diagnostics dict so callers
    (CLI / batch / report) can show what was inferred.
    """
    if load is None or load.empty:
        # Degenerate input — emit a minimal-but-non-trivial 0/50 grid so the
        # caller doesn't crash.
        return (
            (0.0, step_kw, step_kw),
            (0.0, step_kw, step_kw),
            {"peak_kw": 0.0, "avg_kw": 0.0, "annual_mwh": 0.0},
        )
    # 30-min kWh → kW: multiply by 2.
    peak_kw = float(load.max()) * 2.0
    avg_kw = float(load.mean()) * 2.0
    annual_mwh = float(load.sum()) / 1000.0

    def _round_up(x: float, step: float) -> float:
        if x <= 0:
            return 0.0
        return float(step) * float(int((x + step - 1e-6) // step))

    solar_max = max(step_kw, min(_round_up(peak_kw, step_kw), abs_max_kw))
    bess_max = max(
        step_kw,
        min(_round_up(peak_kw * bess_hours_at_peak, step_kw), abs_max_bess_kwh),
    )
    return (
        (0.0, solar_max, step_kw),
        (0.0, bess_max, step_kw),
        {
            "peak_kw": peak_kw,
            "avg_kw": avg_kw,
            "annual_mwh": annual_mwh,
            "bess_hours_at_peak": bess_hours_at_peak,
            "suggested_solar_max_kw": solar_max,
            "suggested_bess_max_kwh": bess_max,
            "step_kw": step_kw,
        },
    )


__all__ = [
    "load_profile",
    "select_tariff",
    "compute_cost_stack",
    "run_sizing_sweep",
    "DEFAULT_COST_STACK_YAML",
    "Year1Summary",
    "CostStackSummary",
    "SweepSummary",
    "TariffSelectionResult",
]


DEFAULT_COST_STACK_YAML = (
    Path(__file__).parent / "data" / "cost_stack_template.yaml"
)


# ---------------------------------------------------------------------------
# Result dataclasses (JSON-friendly)
# ---------------------------------------------------------------------------


@dataclass
class CostStackSummary:
    tariff: str
    total_aud: float
    avg_aud_per_kwh: float
    components: dict[str, float]
    avg_components_aud_per_kwh: dict[str, float]
    total_load_kwh: float
    days: int


@dataclass
class Year1Summary:
    solar_dc_kw: float
    bess_kwh: float
    bess_kw: float
    tariff: str
    baseline_cost_aud: float
    with_system_cost_aud: float
    savings_aud: float
    renewable_pct: float
    ircr_capacity_mw: float
    annual_solar_kwh: float
    annual_bess_throughput_kwh: float
    bess_cycles: float
    dispatch_strategy: str


@dataclass
class ConfigSummary:
    solar_dc_kw: float
    bess_kwh: float
    bess_kw: float
    tariff: str
    ircr_capacity_mw: float
    savings_year1_aud: float
    renewable_pct_year1: float
    capex_aud: float
    npv_aud: float
    irr_pct: Optional[float]
    payback_years: Optional[float]
    # Baseline (no-system) totals — same for every cell within a project,
    # surfaced on each row so the batch_summary can show the no-system bill
    # alongside each sized configuration.
    baseline_cost_year1_aud: Optional[float] = None
    avg_baseline_aud_per_kwh: Optional[float] = None
    # Scenario (with-system) grid-import bill — year-1 $ this cell would
    # actually pay for residual grid imports, plus the residual $/kWh.
    # Distinct from baseline_cost_year1_aud, which is the no-system bill.
    # Surfaced so the batch summary's top-3 rows show what the customer
    # pays *after* the sized system is in place.
    grid_import_cost_year1_aud: Optional[float] = None
    avg_grid_import_aud_per_kwh: Optional[float] = None
    # Stage-2 developer overlay roll-up — None when the config has
    # non-positive self-funded NPV or the developer config is disabled.
    dev_feasible: bool = False
    dev_ppa_min_per_kwh: Optional[float] = None
    dev_ppa_max_per_kwh: Optional[float] = None
    dev_equity_irr_at_ppa_min_pct: Optional[float] = None
    dev_equity_irr_at_ppa_max_pct: Optional[float] = None
    dev_customer_savings_at_ppa_min_aud: Optional[float] = None
    dev_customer_savings_at_ppa_max_aud: Optional[float] = None
    dev_greenpower_premium_year1_aud: Optional[float] = None
    # Developer fees — Development Management is a one-off equity-funded
    # year-0 fee; Annual Asset Management is the recurring fee (year 1
    # value; escalates with opex_escalation_pct thereafter).
    dev_fee_aud: Optional[float] = None
    amc_year1_aud: Optional[float] = None


@dataclass
class SweepSummary:
    n_configs: int
    project_life_years: int
    best: ConfigSummary
    configs: list[ConfigSummary]
    export_paths: dict[str, str]


# ---------------------------------------------------------------------------
# Profile ingestion
# ---------------------------------------------------------------------------


def load_profile(
    path: str | Path,
    nmi: Optional[str] = None,
) -> pd.Series:
    """Load a 30-min kWh load profile from CSV or NEM12.

    Routing is by content sniff first (the AEMO standard NEM12 header is
    ``100,NEM12,...``), with extension as the fallback. NEM12 files often
    arrive with a ``.csv`` extension from various billing portals, so don't
    rely on the suffix alone. The most recent 12 contiguous months are
    returned. ``nmi`` is required when a NEM12 file contains more than one NMI.

    Provenance is stashed on ``series.attrs`` (``source_path``, ``source_type``,
    ``nmi`` for NEM12, ``available_nmis``) so downstream callers — especially
    the report exporter — can surface where the data came from.
    """
    path = Path(path)
    attrs: dict[str, Any] = {"source_path": str(path)}
    is_nem12 = path.suffix.lower() in {".dat", ".nem12"}
    if not is_nem12:
        # Content sniff: NEM12 file starts with a 100 record, often comma-prefixed.
        try:
            with path.open("r", encoding="utf-8", errors="replace") as fh:
                first = fh.readline().strip()
            if first.startswith("100,NEM12") or first.startswith("100,NEM13"):
                is_nem12 = True
        except OSError:
            pass
    if is_nem12:
        blocks = parse_nem12(path)
        nmis = sorted({k[0] for k in blocks.keys()})
        if not nmis:
            raise ValueError(f"No NMI data found in NEM12 file {path}")
        target_nmi = nmi or nmis[0]
        if target_nmi not in nmis:
            raise KeyError(f"NMI {target_nmi!r} not in file (found {nmis})")
        df = net_from_nmi(blocks, target_nmi)
        suffixes = sorted({k[1] for k in blocks.keys() if k[0] == target_nmi})
        attrs.update({
            "source_type": "NEM12",
            "nmi": target_nmi,
            "available_nmis": nmis,
            "channel_suffixes": suffixes,
            "parser": "nemreader",
        })
    else:
        df = _load_csv(path)
        attrs["source_type"] = "CSV"
    check_coverage(df)
    df = select_most_recent_12_months(df)
    series = df["kWh"]
    series.attrs.update(attrs)
    return series


# ---------------------------------------------------------------------------
# Tariff selection
# ---------------------------------------------------------------------------


def select_tariff(
    load: pd.Series,
    voltage: Literal["LV", "HV"] = "LV",
    power_factor: float = 0.9,
    fy_end: Optional[int] = None,
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
) -> TariffSelectionResult:
    """Pick the cheapest non-residential network tariff the load qualifies for.

    ``power_factor`` (default **0.9**) drives the kW → kVA conversion used by
    every demand-billed candidate. Override only when the site's measured
    power factor is known; the default matches WP's typical commercial
    assumption after the Group C tariff audit.

    Set ``exclude_demand_tariffs=True`` to restrict to tariffs that do not bill
    metered or contract demand. Set ``include_rt5_rt6=False`` to exclude the
    RT5/RT6 metered demand tariffs — recommended when the load is forecast or
    synthesised rather than real interval metering.
    """
    site = SiteStandingData(
        tni="WMUR", voltage=voltage, assumed_power_factor=power_factor,
    )
    # Use the FY containing the LATEST interval — that's the price-list year
    # most relevant for forward-looking sizing decisions, and it avoids the
    # selector defaulting to its fallback tariff when the earliest FY in the
    # load predates the vendored price list.
    fy = fy_end if fy_end is not None else fy_end_for(load.index[-1])
    return _select_cheapest_tariff(
        load, site, fy_end=fy,
        exclude_demand_tariffs=exclude_demand_tariffs,
        include_rt5_rt6=include_rt5_rt6,
    )


# ---------------------------------------------------------------------------
# Cost stack
# ---------------------------------------------------------------------------


def compute_cost_stack(
    load: pd.Series,
    tariff: Optional[str] = None,
    yaml_path: str | Path = DEFAULT_COST_STACK_YAML,
    voltage: Literal["LV", "HV"] = "LV",
    power_factor: float = 0.9,
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
) -> CostStackSummary:
    """Compute the full grid-import cost stack.

    When ``tariff`` is ``None`` the cheapest eligible non-residential tariff
    is auto-selected (respecting ``exclude_demand_tariffs`` and ``include_rt5_rt6``).

    ``power_factor`` (default **0.9**) feeds the kW → kVA conversion on
    demand-billed tariffs. Override only when the site's measured pf is known.
    """
    site = SiteStandingData(
        tni="WMUR", voltage=voltage, assumed_power_factor=power_factor,
    )
    cost_inputs = load_cost_stack(yaml_path)
    if tariff is None:
        sel = _select_cheapest_tariff(
            load, site, fy_end=fy_end_for(load.index[-1]),
            exclude_demand_tariffs=exclude_demand_tariffs,
            include_rt5_rt6=include_rt5_rt6,
        )
        tariff = sel.chosen or "RT36"
    res = _compute_cost_stack(load, site, cost_inputs, tariff=tariff)
    total_kwh = float(load.sum())
    components = {
        "energy": res.energy_aud,
        "network": res.network_aud,
        "ircr": res.ircr_aud,
        "ess": res.ess_aud,
        "market_fees": res.market_fees_aud,
        "lgc": res.lgc_aud,
        "stc": res.stc_aud,
        "renewable_product": res.renewable_product_aud,
        "export_revenue": -res.export_revenue_aud,
    }
    return CostStackSummary(
        tariff=tariff,
        total_aud=res.total_aud,
        avg_aud_per_kwh=res.total_aud / max(total_kwh, 1e-9),
        components=components,
        avg_components_aud_per_kwh={
            k: v / max(total_kwh, 1e-9) for k, v in components.items()
        },
        total_load_kwh=total_kwh,
        days=(load.index.max() - load.index.min()).days + 1,
    )


# ---------------------------------------------------------------------------
# Sizing sweep
# ---------------------------------------------------------------------------


def run_sizing_sweep(
    load: pd.Series,
    solar_kw_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    bess_kwh_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    project_life_years: int = 20,
    tariff: Optional[str] = None,
    yaml_path: str | Path = DEFAULT_COST_STACK_YAML,
    voltage: Literal["LV", "HV"] = "LV",
    power_factor: float = 0.9,
    site_standing: Optional[SiteStandingData] = None,
    sizing_dispatch: Literal["rule", "lp"] = "lp",
    project_start: Optional[pd.Timestamp] = None,
    output_dir: Optional[Path] = None,
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
    load_path: Optional[str | Path] = None,
    solar_azimuth_deg: Optional[int] = 0,
    solar_profile_path: Optional[str | Path] = None,
    solar_profile_base_kwp: float = 100.0,
    coupling: Literal["AC", "DC"] = "AC",
    workers: int = 1,
    auto_range: bool = False,
    coarse_refine: bool = False,
    coarse_step_multiplier: int = 4,
    refine_top_n: int = 10,
    refine_window_steps: int = 1,
    per_cell_tariff: bool = True,
    grid_import_cost_multiplier: float = 1.0,
    capex_bess_per_kwh: Optional[float] = None,
    stc_install_year: Optional[int] = None,
    stc_install_month: Optional[int] = None,
    lp_grid_charge: bool = True,
    lp_network_signal: bool = True,
    progress=None,
) -> SweepSummary:
    """Run a sweep over ``(solar_kw, bess_kwh)`` and return JSON-friendly results.

    If ``output_dir`` is provided, write CSV/HTML/PDF + calendar_map.csv there.

    ``workers`` controls process-level parallelism over the sweep grid. ``1`` (default)
    runs serially; values > 1 use a ``ProcessPoolExecutor`` with that many workers.
    Each cell is independent, so wall-clock scales near-linearly up to physical cores.

    ``coarse_refine`` toggles the two-stage rough → refine sweep. When true,
    stage 1 evaluates every fine-grid cell with a year-1 dispatch + analytical
    NPV proxy (``detail="rough"``); stage 2 re-runs only the top-N coarse
    winners with the full 20-year replay (``detail="refined"``). The
    returned ``SweepSummary.configs`` still covers the whole fine grid — each
    row carries its ``detail`` tag so callers can see which numbers are
    precise vs estimated. ``coarse_step_multiplier`` / ``refine_top_n`` /
    ``refine_window_steps`` are tuning knobs documented on
    :class:`~wem_solar_bess_optimiser.domain.types.OptimiserConfig`.

    ``per_cell_tariff`` (default **True**) re-selects the cheapest eligible
    non-residential tariff for **each** sized cell's residual grid_import,
    rather than locking every cell to the tariff that was cheapest for the
    raw, no-system load. Each scenario's with-system cost is then priced
    under whichever tariff suits its dispatched profile best — capturing
    the tariff-switch benefit that often shows up when a system flattens
    kVA enough to flip the customer off a demand tariff onto a flat one.
    The baseline (no-system) side is always priced under the original
    project-level tariff so the savings denominator stays apples-to-apples.
    Set False to revert to the locked-tariff model (one tariff for every
    cell, baseline and with-system alike).

    ``lp_grid_charge`` and ``lp_network_signal`` (both default **True**)
    apply to the LP dispatch only. The LP may charge the battery from the
    grid whenever that lowers the year's cost, and it sees the baseline
    tariff's network charges (time-of-use energy rate and demand charge) on
    top of the volumetric stack and the IRCR peak term. Set either False to
    restrict charging to solar surplus or to dispatch on the volumetric price
    alone, as the LP did before.

    ``site_standing`` supplies the full standing-data record (TNI, distance
    to substation, contract max demand, voltage, power factor) — e.g. from a
    saved web Site. When given it is used verbatim and the ``voltage`` /
    ``power_factor`` scalars are ignored; when ``None`` the scalars build a
    default record (previous behaviour).
    """
    site = site_standing if site_standing is not None else SiteStandingData(
        tni="WMUR", voltage=voltage, assumed_power_factor=power_factor,
    )
    cost_inputs = load_cost_stack(yaml_path)
    # Apply the sensitivity multiplier on a copy so we don't mutate the
    # shared loader output (CostStackInputs is a pydantic model; .copy()
    # gives a shallow clone that's safe to set fields on).
    if grid_import_cost_multiplier is not None and float(grid_import_cost_multiplier) != 1.0:
        cost_inputs = cost_inputs.model_copy(
            update={"grid_import_cost_multiplier": float(grid_import_cost_multiplier)}
        )
    sel: Optional[TariffSelectionResult] = None
    if tariff is None:
        sel = _select_cheapest_tariff(
            load, site, fy_end=fy_end_for(load.index[-1]),
            exclude_demand_tariffs=exclude_demand_tariffs,
            include_rt5_rt6=include_rt5_rt6,
        )
        tariff = sel.chosen or "RT36"
    else:
        # Caller pinned the tariff — still run the selector so the exporter
        # has the alternatives table to display alongside.
        try:
            sel = _select_cheapest_tariff(
                load, site, fy_end=fy_end_for(load.index[-1]),
                exclude_demand_tariffs=exclude_demand_tariffs,
            )
        except Exception:  # noqa: BLE001
            sel = None
    # Source priority for the solar profile:
    #   1. User-supplied CSV (e.g. inputs/solar_profiles/foo.csv)
    #   2. Azimuth-keyed Helioscope CSV under solar_base_data/<azimuth>/
    #   3. Synthetic half-sine fallback (1650 kWh/kWp)
    solar_profile_source = "synthetic"
    solar_annual_kwh_per_kw = 1650.0
    solar_az_used: Optional[int] = None
    solar_user_file: Optional[str] = None
    if solar_profile_path:
        try:
            solar_prof = user_solar_profile(
                solar_profile_path,
                target_index=load.index,
                base_kwp=float(solar_profile_base_kwp),
            )
            solar_profile_source = f"user_csv:{Path(solar_profile_path).name}"
            solar_annual_kwh_per_kw = float(solar_prof.sum())
            solar_user_file = str(solar_profile_path)
        except FileNotFoundError as exc:
            raise FileNotFoundError(
                f"Solar profile file not found: {solar_profile_path}"
            ) from exc
    elif solar_azimuth_deg is not None and list_helioscope_azimuths():
        try:
            solar_prof = helioscope_profile(int(solar_azimuth_deg), target_index=load.index)
            solar_profile_source = (
                f"helioscope_azimuth_{solar_prof.attrs.get('azimuth_used', solar_azimuth_deg)}"
            )
            solar_annual_kwh_per_kw = float(solar_prof.sum())
            solar_az_used = int(solar_prof.attrs.get("azimuth_used", solar_azimuth_deg))
        except FileNotFoundError:
            solar_prof = synthetic_profile(load.index, annual_kwh_per_kw=1650.0)
    else:
        solar_prof = synthetic_profile(load.index, annual_kwh_per_kw=1650.0)
    if project_start is None:
        project_start = pd.Timestamp(load.index[0]).normalize()
    range_diagnostics: dict[str, float] = {}
    if auto_range:
        solar_kw_range, bess_kwh_range, range_diagnostics = suggest_sweep_ranges(load)
        if progress:
            progress(
                "range",
                "auto: solar 0-{:.0f} kW step {:.0f}, bess 0-{:.0f} kWh step {:.0f} "
                "(peak {:.0f} kW, avg {:.1f} kW, annual {:.0f} MWh)".format(
                    range_diagnostics["suggested_solar_max_kw"],
                    range_diagnostics["step_kw"],
                    range_diagnostics["suggested_bess_max_kwh"],
                    range_diagnostics["step_kw"],
                    range_diagnostics["peak_kw"],
                    range_diagnostics["avg_kw"],
                    range_diagnostics["annual_mwh"],
                ),
            )
    opt = OptimiserConfig(
        solar_kw_range=solar_kw_range,
        bess_kwh_range=bess_kwh_range,
        sizing_dispatch=sizing_dispatch,
        lp_grid_charge=lp_grid_charge,
        lp_network_signal=lp_network_signal,
        coarse_refine=coarse_refine,
        coarse_step_multiplier=coarse_step_multiplier,
        refine_top_n=refine_top_n,
        refine_window_steps=refine_window_steps,
    )
    fin_kwargs: dict[str, Any] = {"project_life_years": project_life_years}
    if capex_bess_per_kwh is not None:
        fin_kwargs["capex_bess_per_kwh"] = float(capex_bess_per_kwh)
    # Pin the BESS STC install date (defaults to today + lead time) so the
    # deeming factor used is deterministic within the run and recorded in the
    # exported assumptions.
    _install_y, _install_m = default_stc_install_date()
    fin_kwargs["stc_install_year"] = int(stc_install_year) if stc_install_year is not None else _install_y
    fin_kwargs["stc_install_month"] = int(stc_install_month) if stc_install_month is not None else _install_m
    fin = FinanceConfig(**fin_kwargs)
    ts_kwargs = {
        "exclude_demand_tariffs": exclude_demand_tariffs,
        "include_rt5_rt6": include_rt5_rt6,
        "fy_end": fy_end_for(load.index[-1]),
    }
    sweep = _run_sweep(
        opt, load, solar_prof, site, cost_inputs, fin,
        project_start=project_start, tariff=tariff,
        coupling=coupling,
        workers=workers,
        progress=progress,
        auto_pick_scenario_tariff=per_cell_tariff,
        tariff_selection_kwargs=ts_kwargs,
    )
    sweep.tariff_selection = sel
    configs = [_cfg_to_summary(c) for c in sweep.configs]
    best = _cfg_to_summary(sweep.best_by_objective)
    paths: dict[str, str] = {}
    if output_dir is not None:
        cmap = build_calendar_map(
            load.index, project_start, project_start + pd.DateOffset(years=1)
        )
        assumptions = _build_assumptions_block(
            load_path=load_path,
            load_metadata={
                "annual_mwh": float(load.sum() / 1000.0),
                "interval_count": int(len(load)),
                "interval_minutes": 30,
                "first_interval": str(load.index[0]),
                "last_interval": str(load.index[-1]),
                **{k: v for k, v in load.attrs.items()
                   if k in ("source_type", "nmi", "available_nmis",
                            "channel_suffixes", "parser", "source_path")},
            },
            site=site,
            finance=fin,
            optimiser=opt,
            cost_inputs=cost_inputs,
            tariff=tariff,
            solar_profile_source=solar_profile_source,
            solar_annual_kwh_per_kw=solar_annual_kwh_per_kw,
            extra=_solar_extra(solar_azimuth_deg, solar_az_used, solar_user_file,
                               solar_profile_base_kwp),
            include_rt5_rt6=include_rt5_rt6,
            exclude_demand_tariffs=exclude_demand_tariffs,
        )
        wrote = _export_bundle(
            output_dir, sweep, project_start,
            calendar_map=cmap, assumptions=assumptions,
        )
        paths = {k: str(v) for k, v in wrote.items()}
    return SweepSummary(
        n_configs=len(configs),
        project_life_years=project_life_years,
        best=best,
        configs=configs,
        export_paths=paths,
    )


def _solar_extra(
    requested: Optional[int],
    used: Optional[int],
    user_file: Optional[str],
    base_kwp: float,
) -> Optional[dict[str, Any]]:
    if user_file:
        return {
            "solar_profile_file": user_file,
            "solar_profile_base_kwp": float(base_kwp),
        }
    if used is not None:
        return {
            "solar_azimuth_deg_requested": int(requested) if requested is not None else None,
            "solar_azimuth_deg_used": int(used),
        }
    return None


def _cfg_to_summary(cfg) -> ConfigSummary:
    dev = getattr(cfg, "developer", None)
    dev_eq_irr_at_min = None
    dev_eq_irr_at_max = None
    dev_cust_savings_min = None
    dev_cust_savings_max = None
    dev_greenpower_y1 = None
    dev_fee = None
    amc_y1 = None
    if dev is not None and dev.feasible and dev.price_points:
        # price_points is built with ppa_min as index 0 and ppa_max as -1.
        pp_min = dev.price_points[0]
        pp_max = dev.price_points[-1]
        dev_eq_irr_at_min = pp_min.equity_irr_pct
        dev_eq_irr_at_max = pp_max.equity_irr_pct
        dev_cust_savings_min = pp_min.year1_customer_savings_aud
        dev_cust_savings_max = pp_max.year1_customer_savings_aud
        dev_greenpower_y1 = pp_min.year1_greenpower_aud
        # Fees are constant across price points (depend on capex, not PPA),
        # so reading from pp_min is fine.
        dev_fee = pp_min.dev_fee_aud
        amc_y1 = pp_min.amc_year1_aud
    # Baseline grid-import cost is a project-level constant (doesn't vary
    # by sizing) but we surface it on every cell so the batch summary can
    # render it inline. avg $/kWh is the per-kWh cost of the no-system bill.
    baseline_cost_y1 = float(cfg.year1.baseline_cost_year1)
    load_kwh = float(cfg.year1.grid_import_kwh.index.size) * 0.0  # placeholder
    # The real total load is grid_import + bess_charge - solar_ac - bess_discharge
    # for the no-system case (== grid_import == load). Year1Result captures
    # ircr_breakdown, but the load is also reconstructible from
    # baseline_cost_year1 alone if we know total demand. Cheapest: use the
    # baseline cost-stack total_load via summing grid_import on s0_b0 cells
    # only. For non-baseline rows we still report the same numerator/denom
    # because the load is identical across cells.
    # Reconstruct the year-1 original load from the dispatch artefacts —
    # matches replay._original_load_series, which inverts the
    # apply_coupling_topology balance:
    #   net = load + bess_charge - solar_ac - bess_discharge
    #   grid_import - grid_export = net
    # ⇒ load = grid_import - grid_export - bess_charge + solar_ac + bess_discharge
    load_year1 = float(
        cfg.year1.grid_import_kwh.sum()
        - cfg.year1.grid_export_kwh.sum()
        - cfg.year1.bess_charge_kwh.sum()
        + cfg.year1.solar_ac_kwh.sum()
        + cfg.year1.bess_discharge_kwh.sum()
    )
    avg_baseline = (
        baseline_cost_y1 / load_year1 if load_year1 > 1.0 else None
    )
    # Scenario (with-system) grid-import bill — what the customer pays
    # after the sized system is in place. Denominator is post-system grid
    # import (not total load) because that's the energy the bill is
    # struck on. Net-export cells where grid_import ≈ 0 surface as None
    # rather than a divide-by-near-zero artefact.
    grid_import_y1 = float(cfg.year1.grid_import_kwh.sum())
    grid_import_cost_y1 = float(cfg.year1.with_system_cost_year1)
    avg_grid_import = (
        grid_import_cost_y1 / grid_import_y1 if grid_import_y1 > 1.0 else None
    )
    return ConfigSummary(
        solar_dc_kw=cfg.year1.solar.dc_kw,
        bess_kwh=cfg.year1.bess.energy_kwh,
        bess_kw=cfg.year1.bess.power_kw,
        tariff=cfg.year1.tariff,
        ircr_capacity_mw=cfg.year1.ircr_capacity_mw,
        savings_year1_aud=cfg.year1.savings_year1,
        renewable_pct_year1=cfg.year1.renewable_penetration_year1,
        capex_aud=cfg.capex_aud,
        npv_aud=cfg.npv_aud,
        irr_pct=(cfg.irr * 100) if cfg.irr is not None else None,
        payback_years=cfg.payback_years,
        dev_feasible=bool(dev.feasible) if dev is not None else False,
        dev_ppa_min_per_kwh=(
            dev.ppa_min_per_kwh if (dev is not None and dev.feasible) else None
        ),
        dev_ppa_max_per_kwh=(
            dev.ppa_max_per_kwh if (dev is not None and dev.feasible) else None
        ),
        dev_equity_irr_at_ppa_min_pct=dev_eq_irr_at_min,
        dev_equity_irr_at_ppa_max_pct=dev_eq_irr_at_max,
        dev_customer_savings_at_ppa_min_aud=dev_cust_savings_min,
        dev_customer_savings_at_ppa_max_aud=dev_cust_savings_max,
        dev_greenpower_premium_year1_aud=dev_greenpower_y1,
        dev_fee_aud=dev_fee,
        amc_year1_aud=amc_y1,
        baseline_cost_year1_aud=baseline_cost_y1,
        avg_baseline_aud_per_kwh=avg_baseline,
        grid_import_cost_year1_aud=grid_import_cost_y1,
        avg_grid_import_aud_per_kwh=avg_grid_import,
    )
