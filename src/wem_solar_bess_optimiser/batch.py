"""Run the sizing pipeline over a directory of projects.

Each subdirectory of ``batch_inputs/`` is treated as one project. The first
NEM12 (``.dat`` / ``.nem12``) or generic Interval_Start/kWh CSV in the
subdirectory is used as the load profile. Results land under
``batch_outputs/<YYYYMMDD-HHMMSS>_<batch_name>/<project_ts>_<project>/``,
with a cross-project HTML + PDF summary at the root of the batch folder.
"""
from __future__ import annotations

import datetime as _dt
import json
import re
import sys
import threading
import traceback
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import nullcontext
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable, Optional

import pandas as pd

from .api import (
    DEFAULT_COST_STACK_YAML,
    run_sizing_sweep,
    load_profile,
)
from .branding import BAD, BRAND, BRAND_BG, BRAND_LIGHT, LINE, MUTED
from .domain.types import SiteStandingData
from .io.exporters import _SORT_SCRIPT, _HTML_STYLE  # reuse styles
from .utils.concurrency import RunCancelled, WorkerBudget


_LOAD_EXTENSIONS = (".dat", ".nem12", ".csv")
_PROJECT_NAME_RE = re.compile(r"[^a-zA-Z0-9_-]+")


def _sanitise_project_name(name: str) -> str:
    s = _PROJECT_NAME_RE.sub("-", name.strip()).strip("-_")
    return s or "project"


def _timestamp() -> str:
    return _dt.datetime.now().strftime("%Y%m%d-%H%M%S")


def _random_batch_name() -> str:
    """Same `adjective-animal` convention as scripts/new_run_dir.py."""
    try:
        # Lazy-import the script's word lists so we stay consistent.
        scripts = Path(__file__).resolve().parent.parent.parent / "scripts"
        sys.path.insert(0, str(scripts))
        from new_run_dir import random_name  # type: ignore
        return random_name()
    finally:
        try:
            sys.path.remove(str(Path(__file__).resolve().parent.parent.parent / "scripts"))
        except ValueError:
            pass


def _discover_projects(batch_inputs: Path) -> list[tuple[str, Path]]:
    """Walk ``batch_inputs`` and return ``[(project_name, load_file_path), ...]``."""
    if not batch_inputs.exists():
        return []
    projects: list[tuple[str, Path]] = []
    for entry in sorted(batch_inputs.iterdir()):
        if not entry.is_dir():
            continue
        load_file = _pick_load_file(entry)
        if load_file is None:
            continue
        projects.append((entry.name, load_file))
    return projects


def _pick_load_file(project_dir: Path) -> Optional[Path]:
    """Return the first load file found in a project directory.

    Preference order: NEM12 (.dat / .nem12) > CSV. Within each, alphabetical.
    """
    # NEM12 first.
    for ext in (".dat", ".nem12"):
        candidates = sorted(project_dir.glob(f"*{ext}"))
        if candidates:
            return candidates[0]
    candidates = sorted(project_dir.glob("*.csv"))
    if candidates:
        # Exclude obvious export artefacts (annual_summary.csv etc.).
        for c in candidates:
            if c.name.lower() in {"annual_summary.csv", "calendar_map.csv"}:
                continue
            return c
        return candidates[0]
    return None


@dataclass
class ProjectResult:
    name: str
    load_file: Path
    output_dir: Path
    success: bool
    n_configs: int = 0
    best_npv_aud: Optional[float] = None
    best_irr_pct: Optional[float] = None
    best_solar_kw: Optional[float] = None
    best_bess_kwh: Optional[float] = None
    top3: list[dict[str, Any]] = field(default_factory=list)
    annual_mwh: Optional[float] = None
    nmi: Optional[str] = None
    tariff: Optional[str] = None
    error: Optional[str] = None
    # Stage-2 (developer overlay) roll-up: count + best PPA bracket among
    # positive-NPV configs. Lets the batch summary flag where the PPA
    # model is viable without opening each project.
    dev_feasible_configs: int = 0
    dev_total_positive_npv_configs: int = 0
    dev_best_ppa_min_per_kwh: Optional[float] = None
    dev_best_ppa_max_per_kwh: Optional[float] = None
    dev_best_equity_irr_at_ppa_min_pct: Optional[float] = None
    dev_best_equity_irr_at_ppa_max_pct: Optional[float] = None
    dev_best_customer_savings_at_ppa_min_aud: Optional[float] = None
    dev_best_customer_savings_at_ppa_max_aud: Optional[float] = None
    dev_best_greenpower_premium_year1_aud: Optional[float] = None
    # Size + developer fees of the dev-viable config picked for the
    # batch summary's developer-overlay table. "Best" is the dev-feasible
    # config with the highest year-1 renewable share — that's the lens
    # the user reviews developer-funded scenarios under.
    dev_best_solar_kw: Optional[float] = None
    dev_best_bess_kwh: Optional[float] = None
    dev_best_renewable_pct: Optional[float] = None
    dev_best_dev_fee_aud: Optional[float] = None
    dev_best_amc_year1_aud: Optional[float] = None
    # Baseline (no-system) project-level constants — used to render the
    # s0_b0 row inside per-project top-3 cards and the best-config KPI
    # grid in the per-project report.
    baseline_cost_year1_aud: Optional[float] = None
    avg_baseline_aud_per_kwh: Optional[float] = None
    # The s0_b0 flattened summary, prepended to per-project top-3 cards
    # so reviewers see what a no-system year looks like beside the sized
    # configurations.
    baseline_row: dict[str, Any] = field(default_factory=dict)


@dataclass
class BatchResult:
    batch_dir: Path
    batch_name: str
    started_at: str
    finished_at: str
    projects: list[ProjectResult]


@dataclass
class BatchProject:
    """One project in a batch run: a load file plus optional site identity.

    ``nmi`` disambiguates multi-NMI NEM12 files; ``standing`` carries the
    site's own standing data (voltage, power factor, TNI, distance, CMD)
    so each project is sized and priced under its own site record rather
    than one batch-wide set.
    """

    name: str
    load_path: Path
    nmi: Optional[str] = None
    standing: Optional[SiteStandingData] = None


def run_batch(
    *,
    batch_inputs: Optional[Path] = None,
    projects: Optional[list[BatchProject]] = None,
    batch_outputs: Path,
    batch_name: Optional[str] = None,
    solar_kw_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    bess_kwh_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    project_life_years: int = 20,
    yaml_path: Path = DEFAULT_COST_STACK_YAML,
    voltage: str = "LV",
    power_factor: float = 0.9,
    dispatch: str = "lp",
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
    workers: int = 1,
    auto_range: bool = True,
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
    site_workers: int = 1,
    worker_budget: Optional[WorkerBudget] = None,
    on_project_done: Optional[Callable[[ProjectResult], None]] = None,
    progress=lambda *a, **kw: None,
) -> BatchResult:
    """Run the sizing pipeline over a set of projects.

    Projects come from ``projects=`` (explicit :class:`BatchProject` specs —
    each with its own NMI and standing data) or, when that is ``None``, by
    scanning ``batch_inputs`` for one subfolder per project (the CLI layout;
    specs get ``nmi=None, standing=None`` and the batch-wide ``voltage`` /
    ``power_factor`` scalars apply).

    ``site_workers`` > 1 fans projects across a thread pool; the threads only
    orchestrate — each project's sweep does its CPU work in its own worker
    processes (``workers``), and ``worker_budget`` (shared, atomic) caps the
    total live sweep processes across everything running in the process.
    Defaults (``site_workers=1``, ``worker_budget=None``) preserve the serial
    behaviour.

    ``on_project_done`` fires after each project finishes (success or
    failure) — the web layer streams per-site status into the job row.

    A ``RunCancelled`` raised from ``progress`` propagates out (it is *not*
    recorded as a project failure); queued projects are cancelled.

    ``progress`` is a callback receiving ``(stage, message)`` strings — wire it
    to a TUI log or `print` for interactive feedback.

    ``coarse_refine`` / ``coarse_step_multiplier`` / ``refine_top_n`` /
    ``refine_window_steps`` are forwarded per-project to
    :func:`~wem_solar_bess_optimiser.api.run_sizing_sweep` and turn on the
    two-stage rough → refine sweep. See that function's docstring and
    :class:`~wem_solar_bess_optimiser.domain.types.OptimiserConfig` for
    the per-knob semantics. Off by default — opt-in for large grids.

    The cross-project HTML/PDF summary's "developer-overlay viability"
    table picks one config per project as the "best dev-feasible": the
    dev-feasible cell with the **highest year-1 renewable share** (tie-
    break: lowest PPA floor). That matches how reviewers actually rank
    developer-funded opportunities — most renewable energy delivered to
    the customer wins, then most pricing headroom for the developer.
    """
    started_at = _dt.datetime.now().isoformat(timespec="seconds")
    name = _sanitise_project_name(batch_name) if batch_name else _random_batch_name()
    batch_dir = batch_outputs / f"{_timestamp()}_{name}"
    batch_dir.mkdir(parents=True, exist_ok=False)

    if projects is None:
        if batch_inputs is None:
            raise ValueError("run_batch requires either projects= or batch_inputs=")
        projects = [
            BatchProject(name=n, load_path=p)
            for n, p in _discover_projects(batch_inputs)
        ]
        progress("discover", f"Found {len(projects)} project(s) in {batch_inputs}")
    else:
        progress("discover", f"Running {len(projects)} project(s)")

    # Shared sweep parameters — per-project bits (load, nmi, standing,
    # output dir) are supplied by _run_project.
    sweep_kwargs: dict[str, Any] = dict(
        solar_kw_range=solar_kw_range,
        bess_kwh_range=bess_kwh_range,
        project_life_years=project_life_years,
        yaml_path=yaml_path,
        voltage=voltage,
        power_factor=power_factor,
        sizing_dispatch=dispatch,
        exclude_demand_tariffs=exclude_demand_tariffs,
        include_rt5_rt6=include_rt5_rt6,
        workers=workers,
        auto_range=auto_range,
        coarse_refine=coarse_refine,
        coarse_step_multiplier=coarse_step_multiplier,
        refine_top_n=refine_top_n,
        refine_window_steps=refine_window_steps,
        per_cell_tariff=per_cell_tariff,
        grid_import_cost_multiplier=grid_import_cost_multiplier,
        capex_bess_per_kwh=capex_bess_per_kwh,
        stc_install_year=stc_install_year,
        stc_install_month=stc_install_month,
        lp_grid_charge=lp_grid_charge,
        lp_network_signal=lp_network_signal,
    )

    total = len(projects)
    done_lock = threading.Lock()
    done_count = 0

    def _mark_done(res: ProjectResult) -> None:
        # site_done carries the [done/total] counter the web layer turns
        # into the batch progress %; emitted under a lock so the counter
        # is strictly monotonic even with parallel sites.
        nonlocal done_count
        with done_lock:
            done_count += 1
            d = done_count
        status = "ok" if res.success else f"FAILED: {res.error}"
        progress("site_done", f"[{d}/{total}] {res.name} — {status}")
        if on_project_done is not None:
            on_project_done(res)

    def _run_one(spec: BatchProject) -> ProjectResult:
        def _pprog(stage: str, msg: str, _name: str = spec.name) -> None:
            # Prefix per-project messages so interleaved parallel logs
            # stay attributable.
            progress(stage, f"[{_name}] {msg}")

        res = _run_project(
            spec,
            batch_dir=batch_dir,
            sweep_kwargs=sweep_kwargs,
            worker_budget=worker_budget,
            progress=_pprog,
        )
        _mark_done(res)
        return res

    ordered: list[Optional[ProjectResult]] = [None] * total
    if site_workers <= 1 or total <= 1:
        for i, spec in enumerate(projects):
            ordered[i] = _run_one(spec)  # RunCancelled propagates
    else:
        with ThreadPoolExecutor(
            max_workers=min(site_workers, total), thread_name_prefix="batch-site"
        ) as pool:
            futures = {pool.submit(_run_one, spec): i for i, spec in enumerate(projects)}
            try:
                for fut in as_completed(futures):
                    ordered[futures[fut]] = fut.result()
            except RunCancelled:
                for f in futures:
                    f.cancel()  # queued projects never start
                raise  # running ones stop at their next progress checkpoint
    results = [r for r in ordered if r is not None]

    finished_at = _dt.datetime.now().isoformat(timespec="seconds")
    batch = BatchResult(
        batch_dir=batch_dir,
        batch_name=name,
        started_at=started_at,
        finished_at=finished_at,
        projects=results,
    )

    progress("summary", "Writing cross-project summary…")
    _write_batch_index(batch)
    _write_batch_html(batch)
    _write_batch_pdf(batch)

    return batch


def _run_project(
    spec: BatchProject,
    *,
    batch_dir: Path,
    sweep_kwargs: dict[str, Any],
    worker_budget: Optional[WorkerBudget],
    progress,
) -> ProjectResult:
    """Run one project's sweep and roll up its summary.

    Errors are isolated per project — except ``RunCancelled``, which must
    propagate so a cancelled batch stops instead of recording each
    remaining project as \"failed\" and then \"succeeding\".
    """
    progress("project", f"load: {spec.load_path.name}")
    proj_out = batch_dir / f"{_timestamp()}_{_sanitise_project_name(spec.name)}"
    try:
        load = load_profile(spec.load_path, nmi=spec.nmi)
        reservation = (
            worker_budget.reserve(int(sweep_kwargs.get("workers") or 1))
            if worker_budget is not None
            else nullcontext()
        )
        with reservation:
            sw = run_sizing_sweep(
                load,
                output_dir=proj_out,
                load_path=spec.load_path,
                site_standing=spec.standing,
                progress=progress,
                **sweep_kwargs,
            )
        sorted_configs = sorted(sw.configs, key=lambda c: -c.npv_aud)
        top3 = [_config_summary(c) for c in sorted_configs[:3]]
        # Stage-2 (developer overlay) roll-up — count feasible PPA
        # bands among positive-NPV configs, and remember the best
        # (lowest-floor) bracket so the batch summary can surface
        # viable PPA opportunities at a glance. ConfigSummary carries
        # the dev_* fields flat (see api.ConfigSummary).
        positive_npv = [c for c in sw.configs if c.npv_aud > 0]
        feasible = [c for c in positive_npv if c.dev_feasible]
        # Pick the dev-viable config with the highest year-1 renewable
        # share — that's how reviewers actually rank developer-funded
        # opportunities (more renewable = more of the customer's load
        # served from the system). Tie-break by lowest PPA min so the
        # developer keeps the most pricing headroom.
        best_dev = max(
            feasible,
            key=lambda c: (
                c.renewable_pct_year1 if c.renewable_pct_year1 is not None else -1.0,
                -(c.dev_ppa_min_per_kwh or 0.0),
            ),
            default=None,
        )
        dev_best_min = best_dev.dev_ppa_min_per_kwh if best_dev is not None else None
        dev_best_max = best_dev.dev_ppa_max_per_kwh if best_dev is not None else None
        dev_best_eq_irr_min = (
            best_dev.dev_equity_irr_at_ppa_min_pct if best_dev is not None else None
        )
        dev_best_eq_irr_max = (
            best_dev.dev_equity_irr_at_ppa_max_pct if best_dev is not None else None
        )
        dev_best_cust_save_min = (
            best_dev.dev_customer_savings_at_ppa_min_aud
            if best_dev is not None else None
        )
        dev_best_cust_save_max = (
            best_dev.dev_customer_savings_at_ppa_max_aud
            if best_dev is not None else None
        )
        dev_best_greenpower = (
            best_dev.dev_greenpower_premium_year1_aud
            if best_dev is not None else None
        )
        dev_best_solar = best_dev.solar_dc_kw if best_dev is not None else None
        dev_best_bess = best_dev.bess_kwh if best_dev is not None else None
        dev_best_ren_pct = (
            best_dev.renewable_pct_year1 if best_dev is not None else None
        )
        dev_best_dev_fee = best_dev.dev_fee_aud if best_dev is not None else None
        dev_best_amc = best_dev.amc_year1_aud if best_dev is not None else None
        # Baseline (s0_b0) row + per-project constants for the cards.
        baseline_cfg = next(
            (c for c in sw.configs if c.solar_dc_kw < 1 and c.bess_kwh < 1),
            None,
        )
        baseline_row_dict = _config_summary(baseline_cfg) if baseline_cfg else {}
        baseline_cost = (
            float(baseline_cfg.baseline_cost_year1_aud)
            if baseline_cfg is not None and baseline_cfg.baseline_cost_year1_aud is not None
            else None
        )
        baseline_per_kwh = (
            float(baseline_cfg.avg_baseline_aud_per_kwh)
            if baseline_cfg is not None and baseline_cfg.avg_baseline_aud_per_kwh is not None
            else None
        )
        result = ProjectResult(
            name=spec.name,
            load_file=spec.load_path,
            output_dir=proj_out,
            success=True,
            n_configs=sw.n_configs,
            best_npv_aud=sw.best.npv_aud,
            best_irr_pct=sw.best.irr_pct,
            best_solar_kw=sw.best.solar_dc_kw,
            best_bess_kwh=sw.best.bess_kwh,
            top3=top3,
            annual_mwh=float(load.sum() / 1000.0),
            nmi=str(load.attrs.get("nmi") or "") or None,
            tariff=sw.best.tariff,
            dev_feasible_configs=len(feasible),
            dev_total_positive_npv_configs=len(positive_npv),
            dev_best_ppa_min_per_kwh=dev_best_min,
            dev_best_ppa_max_per_kwh=dev_best_max,
            dev_best_equity_irr_at_ppa_min_pct=dev_best_eq_irr_min,
            dev_best_equity_irr_at_ppa_max_pct=dev_best_eq_irr_max,
            dev_best_customer_savings_at_ppa_min_aud=dev_best_cust_save_min,
            dev_best_customer_savings_at_ppa_max_aud=dev_best_cust_save_max,
            dev_best_greenpower_premium_year1_aud=dev_best_greenpower,
            dev_best_solar_kw=dev_best_solar,
            dev_best_bess_kwh=dev_best_bess,
            dev_best_renewable_pct=dev_best_ren_pct,
            dev_best_dev_fee_aud=dev_best_dev_fee,
            dev_best_amc_year1_aud=dev_best_amc,
            baseline_cost_year1_aud=baseline_cost,
            avg_baseline_aud_per_kwh=baseline_per_kwh,
            baseline_row=baseline_row_dict,
        )
        dev_msg = (
            f", {len(feasible)}/{len(positive_npv)} configs developer-feasible"
            + (f" (best PPA min ${dev_best_min:.4f}/kWh)" if dev_best_min is not None else "")
            if positive_npv else ""
        )
        progress(
            "done",
            f"-> top NPV ${sw.best.npv_aud:,.0f}, top tariff {sw.best.tariff}"
            + dev_msg,
        )
        return result
    except RunCancelled:
        # Not a project failure — the whole batch is being cancelled.
        raise
    except Exception as exc:  # noqa: BLE001
        err = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
        (proj_out.parent / f"{proj_out.name}.error.txt").write_text(err, encoding="utf-8")
        progress("error", f"FAILED: {exc}")
        return ProjectResult(
            name=spec.name,
            load_file=spec.load_path,
            output_dir=proj_out,
            success=False,
            error=str(exc),
        )


def _config_summary(cfg) -> dict[str, Any]:
    """Flatten a ConfigSummary (from SweepSummary.configs) for the batch
    summary JSON. ConfigSummary is the flat JSON-friendly shape produced
    by run_sizing_sweep, NOT the rich ConfigFullResult — fields are
    already flat (no .year1 attribute).
    """
    return {
        "solar_dc_kw": cfg.solar_dc_kw,
        "bess_kwh": cfg.bess_kwh,
        "bess_kw": cfg.bess_kw,
        "tariff": cfg.tariff,
        "ircr_capacity_mw": cfg.ircr_capacity_mw,
        "savings_year1_aud": cfg.savings_year1_aud,
        "renewable_pct_year1": cfg.renewable_pct_year1,
        "capex_aud": cfg.capex_aud,
        "npv_aud": cfg.npv_aud,
        "irr_pct": cfg.irr_pct,
        "payback_years": cfg.payback_years,
        "dev_feasible": cfg.dev_feasible,
        "dev_ppa_min_per_kwh": cfg.dev_ppa_min_per_kwh,
        "dev_ppa_max_per_kwh": cfg.dev_ppa_max_per_kwh,
        "dev_customer_savings_at_ppa_min_aud": cfg.dev_customer_savings_at_ppa_min_aud,
        "dev_customer_savings_at_ppa_max_aud": cfg.dev_customer_savings_at_ppa_max_aud,
        "dev_greenpower_premium_year1_aud": cfg.dev_greenpower_premium_year1_aud,
        "dev_fee_aud": cfg.dev_fee_aud,
        "amc_year1_aud": cfg.amc_year1_aud,
        "baseline_cost_year1_aud": cfg.baseline_cost_year1_aud,
        "avg_baseline_aud_per_kwh": cfg.avg_baseline_aud_per_kwh,
        "grid_import_cost_year1_aud": cfg.grid_import_cost_year1_aud,
        "avg_grid_import_aud_per_kwh": cfg.avg_grid_import_aud_per_kwh,
    }


# ---------------------------------------------------------------------------
# Cross-project summary
# ---------------------------------------------------------------------------


def _write_batch_index(batch: BatchResult) -> None:
    payload = {
        "batch_name": batch.batch_name,
        "started_at": batch.started_at,
        "finished_at": batch.finished_at,
        "batch_dir": str(batch.batch_dir),
        "projects": [
            {
                "name": p.name,
                "load_file": str(p.load_file),
                "output_dir": str(p.output_dir),
                "success": p.success,
                "n_configs": p.n_configs,
                "annual_mwh": p.annual_mwh,
                "nmi": p.nmi,
                "tariff": p.tariff,
                "best_npv_aud": p.best_npv_aud,
                "best_irr_pct": p.best_irr_pct,
                "best_solar_kw": p.best_solar_kw,
                "best_bess_kwh": p.best_bess_kwh,
                "top3": p.top3,
                "error": p.error,
            }
            for p in batch.projects
        ],
    }
    (batch.batch_dir / "batch_index.json").write_text(
        json.dumps(payload, indent=2, default=str), encoding="utf-8",
    )


def _fmt_money(v: Any) -> str:
    if v is None or (isinstance(v, float) and (v != v)):
        return "—"
    # Snap values within ±$0.50 to exactly $0 so floating-point dust on
    # constructed-zero quantities (e.g. customer savings @ PPA max — zero
    # by construction) doesn't render as "$-0".
    if isinstance(v, (int, float)) and abs(v) < 0.5:
        return "$0"
    return f"${v:,.0f}"


def _fmt_pct(v: Any) -> str:
    if v is None:
        return "—"
    return f"{v:.1f}%"


def _fmt_num(v: Any, decimals: int = 1) -> str:
    if v is None:
        return "—"
    return f"{v:,.{decimals}f}"


def _project_card_html(p: ProjectResult) -> str:
    if not p.success:
        return (
            f"<div class='card error'>"
            f"<h3>{p.name}</h3>"
            f"<p class='note muted'>Failed: {p.error}</p>"
            f"</div>"
        )
    rel_dir = Path(p.output_dir.name)
    # Column set deliberately tight so the table fits the card without
    # horizontal scrolling. Each compound column (size, grid import, PPA
    # range, customer-savings range) packs two related numbers into one
    # cell so we stay around 12 columns instead of 16.
    headers = [
        ("size", "Solar / BESS"),
        ("tariff", "Tariff"),
        ("ircr_capacity_mw", "IRCR (MW)"),
        ("renewable_pct_year1", "Renew %"),
        ("savings_year1_aud", "Savings yr-1"),
        ("grid_import_yr1", "Grid import yr-1"),
        ("capex_aud", "Capex"),
        ("npv_aud", "NPV"),
        ("irr_pct", "IRR"),
        ("payback_years", "Payback"),
        ("ppa_range", "PPA range"),
        ("cust_savings_range", "Cust. savings range"),
    ]

    def _ppa_range(cfg: dict[str, Any]) -> str:
        lo, hi = cfg.get("dev_ppa_min_per_kwh"), cfg.get("dev_ppa_max_per_kwh")
        if lo is None and hi is None:
            return "—"
        lo_s = f"${lo:.3f}" if lo is not None else "—"
        hi_s = f"${hi:.3f}" if hi is not None else "—"
        return f"{lo_s}<br>– {hi_s}"

    def _savings_range(cfg: dict[str, Any]) -> str:
        lo = cfg.get("dev_customer_savings_at_ppa_min_aud")
        hi = cfg.get("dev_customer_savings_at_ppa_max_aud")
        if lo is None and hi is None:
            return "—"
        # PPA min → customer keeps the most; PPA max → least. Render
        # best → worst on two lines so the cell stays narrow.
        return f"{_fmt_money(lo)}<br>– {_fmt_money(hi)}"

    def _size_cell(cfg: dict[str, Any]) -> str:
        s = cfg.get("solar_dc_kw")
        b = cfg.get("bess_kwh")
        return (
            f"<td><span class='sz'>{_fmt_num(s, 0)} kW</span>"
            f"<br><span class='sz'>{_fmt_num(b, 0)} kWh</span></td>"
        )

    def _grid_import_cell(cfg: dict[str, Any], use_baseline: bool) -> str:
        """Two-line cell: $/yr-1 (top) + $/kWh (bottom). On baseline
        rows we render the no-system bill; on sized-config rows we
        render the residual bill the customer would actually pay
        *after* the system is installed."""
        if use_baseline:
            total = cfg.get("baseline_cost_year1_aud")
            per_kwh = cfg.get("avg_baseline_aud_per_kwh")
        else:
            total = cfg.get("grid_import_cost_year1_aud")
            per_kwh = cfg.get("avg_grid_import_aud_per_kwh")
        per_kwh_s = (
            f"${per_kwh:.3f}/kWh" if isinstance(per_kwh, (int, float)) else "—"
        )
        return (
            f"<td>{_fmt_money(total)}"
            f"<br><span class='sub'>{per_kwh_s}</span></td>"
        )

    def _cell(key: str, cfg: dict[str, Any], *, is_baseline: bool = False) -> str:
        if key == "size":
            return _size_cell(cfg)
        if key == "grid_import_yr1":
            return _grid_import_cell(cfg, use_baseline=is_baseline)
        if key == "ppa_range":
            return f"<td>{_ppa_range(cfg)}</td>"
        if key == "cust_savings_range":
            return f"<td>{_savings_range(cfg)}</td>"
        v = cfg.get(key)
        if key == "tariff":
            return f"<td>{v or '—'}</td>"
        if key == "ircr_capacity_mw":
            return f"<td>{_fmt_num(v, 3)}</td>"
        if key in ("savings_year1_aud", "capex_aud", "npv_aud"):
            return f"<td>{_fmt_money(v)}</td>"
        if key in ("renewable_pct_year1", "irr_pct"):
            return f"<td>{_fmt_pct(v)}</td>"
        if key == "payback_years":
            return f"<td>{_fmt_num(v, 1)}</td>"
        return f"<td>{v if v is not None else '—'}</td>"

    rows_html: list[str] = []
    # Baseline (no-system) row first — same year-1 load, no system. We
    # render the grid-import column (the only one with a meaningful
    # value at zero sizing) and dash out the sizing-only columns.
    if p.baseline_row:
        cells = ["<td class='baseline-tag'>Baseline</td>"]
        for key, _label in headers:
            if key in ("tariff", "ircr_capacity_mw", "grid_import_yr1"):
                cells.append(_cell(key, p.baseline_row, is_baseline=True))
            elif key == "size":
                cells.append(
                    "<td><span class='sz'>0 kW</span><br>"
                    "<span class='sz'>0 kWh</span></td>"
                )
            else:
                cells.append("<td>—</td>")
        rows_html.append("<tr class='baseline-row'>" + "".join(cells) + "</tr>")
    for rank, cfg in enumerate(p.top3, start=1):
        cells = [f"<td>#{rank}</td>"]
        for key, _label in headers:
            cells.append(_cell(key, cfg))
        rows_html.append("<tr>" + "".join(cells) + "</tr>")
    top_rows = "".join(rows_html)
    header_html = (
        "<thead><tr><th>Rank</th>"
        + "".join(f"<th>{lbl}</th>" for _, lbl in headers)
        + "</tr></thead>"
    )
    meta_bits = [
        f"<b>Load</b>: {p.load_file.name}",
        f"<b>Annual</b>: {p.annual_mwh:,.1f} MWh" if p.annual_mwh else "",
        f"<b>NMI</b>: {p.nmi}" if p.nmi else "",
        f"<b>Configs</b>: {p.n_configs}",
    ]
    meta = " · ".join(b for b in meta_bits if b)
    bundle_link = (
        f"<p class='note'>Full bundle: "
        f"<a href='{rel_dir}/report.html'>{rel_dir}/report.html</a> · "
        f"<a href='{rel_dir}/report.pdf'>PDF</a> · "
        f"<a href='{rel_dir}/annual_summary.csv'>annual_summary.csv</a></p>"
    )
    return (
        f"<div class='card'>"
        f"<h3>{p.name}</h3>"
        f"<p class='note'>{meta}</p>"
        f"<table class='summary'>{header_html}<tbody>{top_rows}</tbody></table>"
        f"{bundle_link}"
        f"</div>"
    )


_BATCH_STYLE = """
<style>
/* The batch summary's per-project + roll-up tables carry many narrow
   columns. Widen the container and switch to a fixed table-layout so
   columns share width evenly and the tables fit without horizontal
   scrolling. Cells word-wrap inside their column. */
body .container { max-width: 1600px; }
.card.error { border-left-color: #b91c1c; }
.batch-grid { display: grid; gap: 16px; grid-template-columns: 1fr; margin-top: 18px; }
.batch-grid .card { background: #fff; border: 1px solid #e2e8f0; border-left: 4px solid #3b82f6;
  border-radius: 8px; padding: 16px 20px; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04);
  min-width: 0; overflow: hidden; }
.batch-grid h3 { margin: 0 0 4px; color: #1e3a8a; font-size: 15px; }
.batch-grid .note { color: #475569; margin: 4px 0; font-size: 12px; }
.batch-grid .note.muted { color: #94a3b8; }
.batch-grid table.summary,
table.summary.dev-feasible {
  width: 100%; margin-top: 8px; table-layout: fixed;
  border-collapse: collapse; font-size: 11.5px;
}
.batch-grid table.summary th,
table.summary.dev-feasible th {
  cursor: default; font-size: 10.5px; padding: 6px 5px;
  text-align: left; vertical-align: bottom;
  color: #1e3a8a; background: #eff6ff;
  border-bottom: 1px solid #cbd5e1;
  word-wrap: break-word; overflow-wrap: break-word; white-space: normal;
}
.batch-grid table.summary td,
table.summary.dev-feasible td {
  padding: 5px 5px; vertical-align: top;
  border-bottom: 1px solid #f1f5f9;
  word-wrap: break-word; overflow-wrap: break-word;
  font-variant-numeric: tabular-nums;
}
.batch-grid table.summary td .sz,
table.summary.dev-feasible td .sz { font-weight: 600; color: #1e3a8a; }
.batch-grid table.summary td .sub,
table.summary.dev-feasible td .sub { color: #64748b; font-size: 10.5px; }
.batch-grid tr.baseline-row { background: #f1f5f9; font-style: italic; color: #475569; }
.batch-grid td.baseline-tag { font-weight: 600; font-style: normal;
  color: #1e3a8a; letter-spacing: 0.02em; }
details.common-assumptions { margin: 12px 0 6px; background: #f8fafc;
  border: 1px solid #e2e8f0; border-radius: 8px; padding: 8px 14px; }
details.common-assumptions > summary { cursor: pointer; font-weight: 600;
  color: #1e3a8a; padding: 4px 0; }
details.common-assumptions h4 { margin: 14px 0 4px; color: #1e3a8a; font-size: 13px; }
details.common-assumptions table.kv { width: auto; max-width: 720px; }
details.common-assumptions table.kv td { padding: 3px 10px; vertical-align: top; }
details.common-assumptions table.kv td:first-child { font-family: ui-monospace, monospace;
  color: #334155; }
details.common-assumptions code { background: #eef2ff; padding: 1px 4px;
  border-radius: 3px; font-size: 11px; color: #1e3a8a; }
</style>
"""

# Swap the legacy navy palette for the canonical brand tokens. Done with
# .replace() so the stylesheet stays a plain literal (f-string brace
# escaping over a whole CSS block is error-prone).
_BATCH_STYLE = (
    _BATCH_STYLE
    .replace("#1e3a8a", BRAND)
    .replace("#3b82f6", BRAND_LIGHT)
    .replace("#eff6ff", BRAND_BG)
    .replace("#eef2ff", BRAND_BG)
    .replace("#b91c1c", BAD)
    .replace("#64748b", MUTED)
    .replace("#e2e8f0", LINE)
)


def _write_batch_html(batch: BatchResult) -> None:
    succ = [p for p in batch.projects if p.success]
    fail = [p for p in batch.projects if not p.success]
    dev_feasible_projects = [
        p for p in succ if p.dev_feasible_configs and p.dev_feasible_configs > 0
    ]
    cards = "".join(_project_card_html(p) for p in batch.projects)
    summary_kpi = (
        f"<div class='kpi-grid'>"
        f"<div class='kpi'><div class='label'>Projects</div>"
        f"<div class='value'>{len(batch.projects)}</div></div>"
        f"<div class='kpi good'><div class='label'>Succeeded</div>"
        f"<div class='value'>{len(succ)}</div></div>"
        f"<div class='kpi {'bad' if fail else ''}'><div class='label'>Failed</div>"
        f"<div class='value'>{len(fail)}</div></div>"
        f"<div class='kpi {'good' if dev_feasible_projects else ''}'>"
        f"<div class='label'>Developer-feasible projects</div>"
        f"<div class='value'>{len(dev_feasible_projects)}</div>"
        f"<div class='sub'>at least one config with viable PPA bracket</div></div>"
        f"</div>"
    )
    dev_table = _dev_feasible_table_html(dev_feasible_projects)
    common_block = _common_assumptions_html(batch)
    html = (
        f"<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>Batch summary — {batch.batch_name}</title>"
        f"{_HTML_STYLE}{_BATCH_STYLE}</head><body>"
        f"<header><h1>Batch run summary</h1>"
        f"<div class='meta'>Batch: <b>{batch.batch_name}</b> · "
        f"Started {batch.started_at} · Finished {batch.finished_at}</div></header>"
        f"<div class='container'>"
        f"<h2>Overview</h2>{summary_kpi}"
        f"{common_block}"
        f"{dev_table}"
        f"<h2>Per-project top 3 configurations (sorted by NPV)</h2>"
        f"<div class='batch-grid'>{cards}</div>"
        f"</div>"
        f"{_SORT_SCRIPT}"
        f"</body></html>"
    )
    (batch.batch_dir / "batch_summary.html").write_text(html, encoding="utf-8")


def _dev_feasible_table_html(projects: list[ProjectResult]) -> str:
    """Roll-up table of developer-feasible projects across the batch.

    One row per project that has at least one viable PPA bracket. Sorted
    by ppa_min ascending so the projects with the most generous developer
    economics float to the top.
    """
    if not projects:
        return (
            "<h2>Developer-overlay viability</h2>"
            "<p class='note muted'>No project in this batch produced a "
            "config where the developer's PPA bracket is feasible "
            "(equity-IRR floor below customer-savings cap). Either the "
            "equity-IRR target is too high for these sites or year-1 "
            "customer savings are too thin to support a PPA at all.</p>"
        )
    # Sort by highest renewable share first — the "top" developer-funded
    # project is the one that delivers the largest renewable penetration
    # to the customer's load. Tie-break by lowest PPA min so the most
    # competitive PPA floor wins.
    rows = sorted(
        projects,
        key=lambda p: (
            -(p.dev_best_renewable_pct if p.dev_best_renewable_pct is not None else -1.0),
            p.dev_best_ppa_min_per_kwh
            if p.dev_best_ppa_min_per_kwh is not None else float("inf"),
        ),
    )
    body = ""
    for p in rows:
        ppa_range = "—"
        if p.dev_best_ppa_min_per_kwh is not None or p.dev_best_ppa_max_per_kwh is not None:
            lo_s = (
                f"${p.dev_best_ppa_min_per_kwh:.3f}"
                if p.dev_best_ppa_min_per_kwh is not None else "—"
            )
            hi_s = (
                f"${p.dev_best_ppa_max_per_kwh:.3f}"
                if p.dev_best_ppa_max_per_kwh is not None else "—"
            )
            ppa_range = f"{lo_s}<br>– {hi_s}"
        eq_irr_range = "—"
        if (
            p.dev_best_equity_irr_at_ppa_min_pct is not None
            or p.dev_best_equity_irr_at_ppa_max_pct is not None
        ):
            lo = (
                f"{p.dev_best_equity_irr_at_ppa_min_pct:.1f}%"
                if p.dev_best_equity_irr_at_ppa_min_pct is not None else "—"
            )
            hi = (
                f"{p.dev_best_equity_irr_at_ppa_max_pct:.1f}%"
                if p.dev_best_equity_irr_at_ppa_max_pct is not None else "—"
            )
            eq_irr_range = f"{lo}<br>– {hi}"
        cust_save_range = "—"
        if (
            p.dev_best_customer_savings_at_ppa_min_aud is not None
            or p.dev_best_customer_savings_at_ppa_max_aud is not None
        ):
            cust_save_range = (
                f"{_fmt_money(p.dev_best_customer_savings_at_ppa_min_aud)}<br>"
                f"– {_fmt_money(p.dev_best_customer_savings_at_ppa_max_aud)}"
            )
        ren_pct = (
            f"{p.dev_best_renewable_pct:.1f}%"
            if p.dev_best_renewable_pct is not None else "—"
        )
        size_cell = (
            f"<span class='sz'>{_fmt_num(p.dev_best_solar_kw, 0)} kW</span><br>"
            f"<span class='sz'>{_fmt_num(p.dev_best_bess_kwh, 0)} kWh</span>"
        )
        fees_cell = (
            f"{_fmt_money(p.dev_best_dev_fee_aud)}<br>"
            f"<span class='sub'>+ {_fmt_money(p.dev_best_amc_year1_aud)}/yr</span>"
        )
        body += (
            f"<tr>"
            f"<td>{p.name}</td>"
            f"<td>{p.nmi or '—'}</td>"
            f"<td>{p.tariff or '—'}</td>"
            f"<td>{ren_pct}</td>"
            f"<td>{size_cell}</td>"
            f"<td>{_fmt_money(p.best_npv_aud)}</td>"
            f"<td>{p.dev_feasible_configs}/{p.dev_total_positive_npv_configs}</td>"
            f"<td>{ppa_range}</td>"
            f"<td>{eq_irr_range}</td>"
            f"<td>{cust_save_range}</td>"
            f"<td>{_fmt_money(p.dev_best_greenpower_premium_year1_aud)}</td>"
            f"<td>{fees_cell}</td>"
            f"</tr>"
        )
    return (
        "<h2>Developer-overlay viability — sorted by renewable share (highest first)</h2>"
        "<p class='note'>One row per project: the dev-feasible config with the "
        "<b>highest year-1 renewable share</b> (tie-break: cheapest PPA floor). "
        "Compound columns show two numbers stacked — <b>PPA range</b> = min/max "
        "$/kWh (floor = lowest the developer can charge while hitting the "
        "equity-IRR floor; ceiling = highest before the customer's year-1 saving "
        "goes negative); <b>Equity IRR range</b> = IRR at floor / ceiling; "
        "<b>Customer savings</b> = year-1 $ the customer keeps at each end of "
        "the PPA range; <b>Fees</b> = one-off year-0 dev mgmt fee + annual asset "
        "mgmt fee (year-1, escalates with OPEX). <b>GreenPower premium</b> is the "
        "renewable product uplift on all imports (constant across the PPA bracket).</p>"
        "<table class='summary dev-feasible'>"
        "<thead><tr>"
        "<th>Project</th><th>NMI</th><th>Tariff</th>"
        "<th>Renew %</th><th>Solar / BESS</th>"
        "<th>Best NPV</th>"
        "<th>Viable / +NPV</th>"
        "<th>PPA range</th>"
        "<th>Equity IRR range</th>"
        "<th>Customer savings</th>"
        "<th>GreenPower yr-1</th>"
        "<th>Fees (dev / amc)</th>"
        "</tr></thead>"
        f"<tbody>{body}</tbody></table>"
    )


def _common_assumptions_html(batch: BatchResult) -> str:
    """Collapsible block of assumptions that are identical across all
    successful projects in the batch. We compare each project's
    ``assumptions.json`` field-by-field and only show values that match
    everywhere — anything that varies per site (load file, NMI, tariff)
    falls out automatically.

    Focus is energy & capex inputs (finance, system, cost stack, tool)
    since those are the per-batch knobs people typically want to verify
    at a glance.
    """
    succ = [p for p in batch.projects if p.success]
    if not succ:
        return ""
    docs: list[dict] = []
    for p in succ:
        fp = p.output_dir / "assumptions.json"
        if not fp.exists():
            continue
        try:
            docs.append(json.loads(fp.read_text(encoding="utf-8")))
        except (OSError, json.JSONDecodeError):
            continue
    if not docs:
        return ""

    # Sections to surface (in display order). Everything else (load,
    # site, solar_profile) varies per project and lives in the
    # per-project card / report.
    sections = [
        ("tool", "Tool / pricing-list version"),
        ("finance", "Finance — capex, opex, discounting"),
        ("system_assumptions", "System assumptions — solar & BESS"),
        ("cost_stack_summary", "Cost stack — energy, IRCR, renewable product"),
        ("optimiser", "Optimiser sweep"),
    ]

    def _common_keys(section: str) -> list[tuple[str, Any]]:
        # A key is "common" iff present in every doc's section AND every
        # value is equal (by repr — handles nested dicts/lists).
        first = docs[0].get(section) or {}
        if not isinstance(first, dict):
            return []
        out: list[tuple[str, Any]] = []
        for k, v in first.items():
            if not all(
                isinstance(d.get(section), dict) and k in d[section]
                and repr(d[section][k]) == repr(v)
                for d in docs
            ):
                continue
            out.append((k, v))
        return out

    def _fmt_value(v: Any) -> str:
        if v is None:
            return "—"
        if isinstance(v, bool):
            return "yes" if v else "no"
        if isinstance(v, (int, float)):
            return f"{v:,g}" if isinstance(v, float) else str(v)
        if isinstance(v, (list, tuple, dict)):
            return f"<code>{json.dumps(v, default=str)}</code>"
        return str(v)

    section_blocks: list[str] = []
    for key, label in sections:
        rows = _common_keys(key)
        if not rows:
            continue
        items = "".join(
            f"<tr><td>{k}</td><td>{_fmt_value(v)}</td></tr>" for k, v in rows
        )
        section_blocks.append(
            f"<h4>{label}</h4>"
            f"<table class='summary kv'><tbody>{items}</tbody></table>"
        )
    if not section_blocks:
        return ""
    return (
        "<details class='common-assumptions'>"
        "<summary>Common energy & capex assumptions "
        f"(shared by all {len(docs)} project(s))</summary>"
        "<p class='note muted'>Fields with identical values across every "
        "successful project's <code>assumptions.json</code>. Per-site "
        "values (load file, NMI, tariff) are in each project's report.</p>"
        + "".join(section_blocks)
        + "</details>"
    )


def _write_batch_pdf(batch: BatchResult) -> None:
    try:
        from reportlab.lib import colors
        from reportlab.lib.pagesizes import A4, landscape
        from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
        from reportlab.lib.units import mm
        from reportlab.platypus import (
            SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether,
        )
    except Exception as exc:  # pragma: no cover
        (batch.batch_dir / "batch_summary_pdf.error.txt").write_text(str(exc), encoding="utf-8")
        return

    path = batch.batch_dir / "batch_summary.pdf"
    styles = getSampleStyleSheet()
    h1 = ParagraphStyle("bh1", parent=styles["Heading1"], textColor=colors.HexColor(BRAND),
                        fontSize=18, spaceAfter=4)
    h2 = ParagraphStyle("bh2", parent=styles["Heading2"], textColor=colors.HexColor(BRAND),
                        fontSize=13, spaceBefore=12, spaceAfter=4)
    body = ParagraphStyle("bbody", parent=styles["BodyText"], fontSize=9, leading=12)
    muted = ParagraphStyle("bmuted", parent=body, textColor=colors.HexColor(MUTED), fontSize=8)

    doc = SimpleDocTemplate(
        str(path), pagesize=landscape(A4),
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title=f"Batch summary {batch.batch_name}",
    )
    elements: list = []
    elements.append(Paragraph(f"Batch run: {batch.batch_name}", h1))
    elements.append(Paragraph(
        f"Started {batch.started_at} · Finished {batch.finished_at} · "
        f"{len(batch.projects)} project(s) "
        f"({len([p for p in batch.projects if p.success])} ok, "
        f"{len([p for p in batch.projects if not p.success])} failed)",
        muted,
    ))

    for p in batch.projects:
        meta_parts = [
            f"Load file: {p.load_file.name}",
            f"Annual: {p.annual_mwh:,.1f} MWh" if p.annual_mwh else "",
            f"NMI: {p.nmi}" if p.nmi else "",
            f"Configs evaluated: {p.n_configs}" if p.n_configs else "",
        ]
        meta = " | ".join(x for x in meta_parts if x)
        elements.append(Paragraph(p.name, h2))
        elements.append(Paragraph(meta, muted))
        if not p.success:
            elements.append(Paragraph(f"FAILED: {p.error}", muted))
            elements.append(Spacer(1, 6))
            continue
        head = [
            "Rank", "Solar (kW)", "BESS (kWh)", "WP tariff", "IRCR (MW)",
            "Savings yr-1", "Renewable %", "Capex", "NPV", "IRR", "Payback",
        ]
        rows: list[list[str]] = []
        for rank, cfg in enumerate(p.top3, start=1):
            rows.append([
                f"#{rank}",
                _fmt_num(cfg.get("solar_dc_kw"), 0),
                _fmt_num(cfg.get("bess_kwh"), 0),
                cfg.get("tariff") or "—",
                _fmt_num(cfg.get("ircr_capacity_mw"), 3),
                _fmt_money(cfg.get("savings_year1_aud")),
                _fmt_pct(cfg.get("renewable_pct_year1")),
                _fmt_money(cfg.get("capex_aud")),
                _fmt_money(cfg.get("npv_aud")),
                _fmt_pct(cfg.get("irr_pct")),
                _fmt_num(cfg.get("payback_years"), 1),
            ])
        t = Table([head] + rows, repeatRows=1)
        t.setStyle(TableStyle([
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BRAND_BG)),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(BRAND)),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.2, colors.HexColor(LINE)),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
        ]))
        elements.append(KeepTogether([t, Spacer(1, 6)]))

    doc.build(elements)
