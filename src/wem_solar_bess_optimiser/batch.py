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
import traceback
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Optional

import pandas as pd

from .api import (
    DEFAULT_COST_STACK_YAML,
    run_sizing_sweep,
    load_profile,
)
from .io.exporters import _SORT_SCRIPT, _HTML_STYLE  # reuse styles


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


@dataclass
class BatchResult:
    batch_dir: Path
    batch_name: str
    started_at: str
    finished_at: str
    projects: list[ProjectResult]


def run_batch(
    *,
    batch_inputs: Path,
    batch_outputs: Path,
    batch_name: Optional[str] = None,
    solar_kw_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    bess_kwh_range: tuple[float, float, float] = (0.0, 500.0, 50.0),
    project_life_years: int = 20,
    yaml_path: Path = DEFAULT_COST_STACK_YAML,
    voltage: str = "LV",
    power_factor: float = 0.9,
    dispatch: str = "rule",
    exclude_demand_tariffs: bool = False,
    include_rt5_rt6: bool = True,
    workers: int = 1,
    auto_range: bool = True,
    progress=lambda *a, **kw: None,
) -> BatchResult:
    """Run the sizing pipeline over every project subfolder in ``batch_inputs``.

    ``progress`` is a callback receiving ``(stage, message)`` strings — wire it
    to a TUI log or `print` for interactive feedback.
    """
    started_at = _dt.datetime.now().isoformat(timespec="seconds")
    name = _sanitise_project_name(batch_name) if batch_name else _random_batch_name()
    batch_dir = batch_outputs / f"{_timestamp()}_{name}"
    batch_dir.mkdir(parents=True, exist_ok=False)

    projects = _discover_projects(batch_inputs)
    progress("discover", f"Found {len(projects)} project(s) in {batch_inputs}")

    results: list[ProjectResult] = []
    for i, (proj_name, load_path) in enumerate(projects, start=1):
        progress(
            "project",
            f"[{i}/{len(projects)}] {proj_name} — load: {load_path.name}",
        )
        proj_out = batch_dir / f"{_timestamp()}_{_sanitise_project_name(proj_name)}"
        try:
            load = load_profile(load_path)
            sw = run_sizing_sweep(
                load,
                solar_kw_range=solar_kw_range,
                bess_kwh_range=bess_kwh_range,
                project_life_years=project_life_years,
                yaml_path=yaml_path,
                voltage=voltage,  # type: ignore[arg-type]
                power_factor=power_factor,
                sizing_dispatch=dispatch,  # type: ignore[arg-type]
                output_dir=proj_out,
                exclude_demand_tariffs=exclude_demand_tariffs,
                include_rt5_rt6=include_rt5_rt6,
                load_path=load_path,
                workers=workers,
                auto_range=auto_range,
                progress=progress,
            )
            sorted_configs = sorted(sw.configs, key=lambda c: -c.npv_aud)
            top3 = [_config_summary(c) for c in sorted_configs[:3]]
            # Stage-2 (developer overlay) roll-up — count feasible PPA
            # bands among positive-NPV configs, and remember the best
            # (widest, lowest-floor) bracket so the batch summary can
            # surface viable PPA opportunities at a glance.
            positive_npv = [c for c in sw.configs if c.npv_aud > 0]
            feasible = [
                c for c in positive_npv
                if getattr(c, "developer", None) is not None
                and c.developer.feasible
            ]
            best_dev = min(
                feasible,
                key=lambda c: c.developer.ppa_min_per_kwh
                if c.developer.ppa_min_per_kwh is not None else float("inf"),
                default=None,
            )
            dev_best_min = (
                best_dev.developer.ppa_min_per_kwh if best_dev is not None else None
            )
            dev_best_max = (
                best_dev.developer.ppa_max_per_kwh if best_dev is not None else None
            )
            dev_best_eq_irr = None
            if best_dev is not None and best_dev.developer.price_points:
                dev_best_eq_irr = best_dev.developer.price_points[0].equity_irr_pct
            results.append(ProjectResult(
                name=proj_name,
                load_file=load_path,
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
                dev_best_equity_irr_at_ppa_min_pct=dev_best_eq_irr,
            ))
            dev_msg = (
                f", {len(feasible)}/{len(positive_npv)} configs developer-feasible"
                + (f" (best PPA min ${dev_best_min:.4f}/kWh)" if dev_best_min is not None else "")
                if positive_npv else ""
            )
            progress(
                "done",
                f"  -> top NPV ${sw.best.npv_aud:,.0f}, top tariff {sw.best.tariff}"
                + dev_msg,
            )
        except Exception as exc:  # noqa: BLE001
            err = f"{type(exc).__name__}: {exc}\n{traceback.format_exc()}"
            (proj_out.parent / f"{proj_out.name}.error.txt").write_text(err, encoding="utf-8")
            results.append(ProjectResult(
                name=proj_name,
                load_file=load_path,
                output_dir=proj_out,
                success=False,
                error=str(exc),
            ))
            progress("error", f"  FAILED: {exc}")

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


def _config_summary(cfg) -> dict[str, Any]:
    dev = getattr(cfg, "developer", None)
    return {
        "solar_dc_kw": cfg.year1.solar.dc_kw,
        "bess_kwh": cfg.year1.bess.energy_kwh,
        "bess_kw": cfg.year1.bess.power_kw,
        "tariff": cfg.year1.tariff,
        "ircr_capacity_mw": cfg.year1.ircr_capacity_mw,
        "savings_year1_aud": cfg.year1.savings_year1,
        "renewable_pct_year1": cfg.year1.renewable_penetration_year1,
        "capex_aud": cfg.capex_aud,
        "npv_aud": cfg.npv_aud,
        "irr_pct": (cfg.irr * 100) if cfg.irr is not None else None,
        "payback_years": cfg.payback_years,
        # Stage-2 developer overlay surfaced into the batch summary so the
        # cross-project view can highlight where the PPA model is viable.
        "dev_feasible": bool(dev.feasible) if dev is not None else False,
        "dev_ppa_min_per_kwh": dev.ppa_min_per_kwh if (dev is not None and dev.feasible) else None,
        "dev_ppa_max_per_kwh": dev.ppa_max_per_kwh if (dev is not None and dev.feasible) else None,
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
    top_rows = ""
    headers = [
        ("solar_dc_kw", "Solar (kW)"),
        ("bess_kwh", "BESS (kWh)"),
        ("tariff", "WP tariff"),
        ("ircr_capacity_mw", "IRCR (MW)"),
        ("savings_year1_aud", "Savings yr-1"),
        ("renewable_pct_year1", "Renewable %"),
        ("capex_aud", "Capex"),
        ("npv_aud", "NPV"),
        ("irr_pct", "IRR"),
        ("payback_years", "Payback (yr)"),
    ]
    for rank, cfg in enumerate(p.top3, start=1):
        cells = [f"<td>#{rank}</td>"]
        for key, _label in headers:
            v = cfg.get(key)
            if key == "tariff":
                cells.append(f"<td>{v or '—'}</td>")
            elif key in ("solar_dc_kw", "bess_kwh"):
                cells.append(f"<td>{_fmt_num(v, 0)}</td>")
            elif key == "ircr_capacity_mw":
                cells.append(f"<td>{_fmt_num(v, 3)}</td>")
            elif key in ("savings_year1_aud", "capex_aud", "npv_aud"):
                cells.append(f"<td>{_fmt_money(v)}</td>")
            elif key in ("renewable_pct_year1", "irr_pct"):
                cells.append(f"<td>{_fmt_pct(v)}</td>")
            elif key == "payback_years":
                cells.append(f"<td>{_fmt_num(v, 1)}</td>")
            else:
                cells.append(f"<td>{v}</td>")
        top_rows += "<tr>" + "".join(cells) + "</tr>"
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
.card.error { border-left-color: #b91c1c; }
.batch-grid { display: grid; gap: 16px; grid-template-columns: 1fr; margin-top: 18px; }
.batch-grid .card { background: #fff; border: 1px solid #e2e8f0; border-left: 4px solid #3b82f6;
  border-radius: 8px; padding: 16px 20px; box-shadow: 0 1px 3px rgba(15, 23, 42, 0.04); }
.batch-grid h3 { margin: 0 0 4px; color: #1e3a8a; font-size: 15px; }
.batch-grid .note { color: #475569; margin: 4px 0; font-size: 12px; }
.batch-grid .note.muted { color: #94a3b8; }
.batch-grid table.summary th { cursor: default; }
.batch-grid table.summary { width: 100%; margin-top: 8px; }
</style>
"""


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
    html = (
        f"<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>Batch summary — {batch.batch_name}</title>"
        f"{_HTML_STYLE}{_BATCH_STYLE}</head><body>"
        f"<header><h1>Batch run summary</h1>"
        f"<div class='meta'>Batch: <b>{batch.batch_name}</b> · "
        f"Started {batch.started_at} · Finished {batch.finished_at}</div></header>"
        f"<div class='container'>"
        f"<h2>Overview</h2>{summary_kpi}"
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
    rows = sorted(
        projects,
        key=lambda p: (
            p.dev_best_ppa_min_per_kwh
            if p.dev_best_ppa_min_per_kwh is not None else float("inf")
        ),
    )
    body = ""
    for p in rows:
        ppa_min = (
            f"${p.dev_best_ppa_min_per_kwh:.4f}/kWh"
            if p.dev_best_ppa_min_per_kwh is not None else "—"
        )
        ppa_max = (
            f"${p.dev_best_ppa_max_per_kwh:.4f}/kWh"
            if p.dev_best_ppa_max_per_kwh is not None else "—"
        )
        eq_irr = (
            f"{p.dev_best_equity_irr_at_ppa_min_pct:.1f}%"
            if p.dev_best_equity_irr_at_ppa_min_pct is not None else "—"
        )
        body += (
            f"<tr>"
            f"<td>{p.name}</td>"
            f"<td>{p.nmi or '—'}</td>"
            f"<td>{p.tariff or '—'}</td>"
            f"<td>{_fmt_money(p.best_npv_aud)}</td>"
            f"<td>{p.dev_feasible_configs}/{p.dev_total_positive_npv_configs}</td>"
            f"<td>{ppa_min}</td>"
            f"<td>{ppa_max}</td>"
            f"<td>{eq_irr}</td>"
            f"</tr>"
        )
    return (
        "<h2>Developer-overlay viability — projects with at least one viable PPA bracket</h2>"
        "<p class='note'>Best developer bracket per project. <b>PPA min</b> is the "
        "smallest $/kWh the developer can charge while still hitting the equity-IRR "
        "floor; <b>PPA max</b> is the largest before year-1 customer savings go "
        "negative; <b>Equity IRR at min</b> is the equity return at the floor "
        "(i.e. exactly the IRR target by construction).</p>"
        "<div class='table-scroll'><table class='summary'>"
        "<thead><tr>"
        "<th>Project</th><th>NMI</th><th>Best WP tariff</th><th>Best self-funded NPV</th>"
        "<th>Feasible / +NPV configs</th>"
        "<th>Best PPA min</th><th>Best PPA max</th><th>Equity IRR at min</th>"
        "</tr></thead>"
        f"<tbody>{body}</tbody></table></div>"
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
    h1 = ParagraphStyle("bh1", parent=styles["Heading1"], textColor=colors.HexColor("#1e3a8a"),
                        fontSize=18, spaceAfter=4)
    h2 = ParagraphStyle("bh2", parent=styles["Heading2"], textColor=colors.HexColor("#1e3a8a"),
                        fontSize=13, spaceBefore=12, spaceAfter=4)
    body = ParagraphStyle("bbody", parent=styles["BodyText"], fontSize=9, leading=12)
    muted = ParagraphStyle("bmuted", parent=body, textColor=colors.HexColor("#64748b"), fontSize=8)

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
            ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#eff6ff")),
            ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
            ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
            ("FONTSIZE", (0, 0), (-1, -1), 8),
            ("ALIGN", (0, 0), (-1, -1), "LEFT"),
            ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
            ("INNERGRID", (0, 0), (-1, -1), 0.2, colors.HexColor("#e2e8f0")),
            ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor("#f8fafc")]),
        ]))
        elements.append(KeepTogether([t, Spacer(1, 6)]))

    doc.build(elements)
