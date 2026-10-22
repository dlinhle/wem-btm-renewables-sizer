"""CSV / HTML / PDF / XLSX exporters.

The bundle is the single source of truth a stakeholder takes away from a run:
the CSV is for spreadsheet poking, the HTML is the friendly readable report,
the PDF is the print-ready summary, the per-config XLSX is the full cashflow
model. They share a common pretty-formatting layer so numbers, units, and
percentages line up across formats.
"""
from __future__ import annotations

import json
import re
from dataclasses import asdict, is_dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Optional

import numpy as np
import pandas as pd

from .. import ACTIVE_FY_PRICE_LIST, __version__, branding
from ..branding import (
    BRAND, BRAND_LIGHT, BRAND_BG, ACCENT, INK, MUTED, LINE, BG,
    GOOD, GOOD_BG, BAD, WARN, WARN_BG, CHART_SERIES, hex6,
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _serialise(obj: Any) -> Any:
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, pd.Series):
        return obj.tolist()
    return str(obj)


def _energy_breakdown(cfg) -> tuple[float, float, float]:
    """(grid_import_mwh, renewable_supplied_mwh, total_load_mwh) for one config.

    Renewable supplied = load - grid_import. This naturally captures solar
    self-consumption + BESS discharge to load, while ignoring grid-charged
    BESS energy (which never displaces grid imports on net).
    """
    grid_import_kwh = float(cfg.year1.grid_import_kwh.sum())
    served_kwh = (
        grid_import_kwh
        + float(cfg.year1.annual_solar_self_consumption_kwh)
        + float(cfg.year1.bess_discharge_kwh.sum())
    )
    # Original (pre-system) load = grid_import + solar_self + bess_discharge,
    # adjusted by RTE/timing slack. Use renewable_pen for a more stable check.
    renewable_kwh = max(0.0, served_kwh - grid_import_kwh)
    return grid_import_kwh / 1000.0, renewable_kwh / 1000.0, served_kwh / 1000.0


_CONFIG_ID_RE = re.compile(r"[^a-zA-Z0-9_.-]+")


def _safe_config_id(config_id: str) -> str:
    return _CONFIG_ID_RE.sub("_", config_id) or "cfg"


def _write_cashflow_xlsx(
    path: Path, cfg, project_start: pd.Timestamp,
    annual_load_kwh: float = 0.0,
    tariff_alternatives: list[dict] | None = None,
) -> None:
    """Write a per-config cashflow XLSX in financial-model layout.

    Best-practice conventions:
      * Time flows **left to right** — Year 0 is the capex column, Year 1..N are
        operating years, with a trailing **Total** column.
      * Line items are grouped in named sections (Energy volumes, Performance,
        Costs, Cashflow, Returns).
      * Number formats: ``$#,##0;[Red]($#,##0)`` for AUD, ``0.0%`` for shares,
        ``#,##0.0`` for MWh, ``0.000`` for MW.
      * Frozen header row and label column for easy navigation.
      * Negatives shown in red with parentheses (accounting style).
    """
    from openpyxl import Workbook
    from openpyxl.styles import Alignment, Border, Font, PatternFill, Side
    from openpyxl.utils import get_column_letter

    wb = Workbook()

    # ------------------------------------------------------------------
    # Shared styles
    # ------------------------------------------------------------------
    BRAND = hex6(branding.BRAND)
    BRAND_BG = hex6(branding.BRAND_BG)
    SECTION_BG = "F1F5F9"
    LINE_GREY = "CBD5E1"

    title_font = Font(name="Calibri", size=14, bold=True, color=BRAND)
    header_font = Font(name="Calibri", size=11, bold=True, color="FFFFFF")
    section_font = Font(name="Calibri", size=11, bold=True, color=BRAND)
    label_font = Font(name="Calibri", size=10)
    label_bold = Font(name="Calibri", size=10, bold=True)
    value_font = Font(name="Calibri", size=10)
    muted_font = Font(name="Calibri", size=10, italic=True, color=hex6(MUTED))

    header_fill = PatternFill("solid", fgColor=BRAND)
    section_fill = PatternFill("solid", fgColor=SECTION_BG)
    brand_bg_fill = PatternFill("solid", fgColor=BRAND_BG)

    thin = Side(style="thin", color=LINE_GREY)
    bottom_border = Border(bottom=thin)

    fmt_money = '"$"#,##0;[Red]("$"#,##0);"—"'
    fmt_money_cell = '"$"#,##0;[Red]("$"#,##0)'
    fmt_mwh = '#,##0.0;[Red]-#,##0.0;"—"'
    fmt_mw = '0.000;[Red]-0.000;"—"'
    fmt_pct = '0.0%;[Red]-0.0%;"—"'
    fmt_kw = '#,##0;[Red]-#,##0;"—"'
    fmt_int = "0"

    # ------------------------------------------------------------------
    # Sheet 1 — Summary (one-page snapshot)
    # ------------------------------------------------------------------
    ws = wb.active
    ws.title = "Summary"
    ws["A1"] = f"Configuration {cfg.year1.config_id}"
    ws["A1"].font = title_font
    ws.merge_cells("A1:B1")
    ws["A2"] = f"Project start: {project_start.date()}  ·  Generated {datetime.now().isoformat(timespec='seconds')}"
    ws["A2"].font = muted_font
    ws.merge_cells("A2:B2")

    summary_rows: list[tuple[str, Any, str]] = [
        ("System", None, "section"),
        ("Solar (kW DC)", cfg.year1.solar.dc_kw, fmt_kw),
        ("Inverter (kW AC)", cfg.year1.solar.inverter_kw, fmt_kw),
        ("BESS energy (kWh)", cfg.year1.bess.energy_kwh, fmt_kw),
        ("BESS power (kW)", cfg.year1.bess.power_kw, fmt_kw),
        ("WP network tariff", cfg.year1.tariff or "—", None),
        ("Project life (years)", len(cfg.savings_by_year), fmt_int),
        ("Capital & financials", None, "section"),
        ("Capex (AUD)", cfg.capex_aud, fmt_money_cell),
        ("NPV (AUD)", cfg.npv_aud, fmt_money_cell),
        ("IRR", (cfg.irr if cfg.irr is not None else None), fmt_pct),
        ("Payback (years)", cfg.payback_years, "0.0"),
        ("Year-1 baselines", None, "section"),
        ("Baseline cost (AUD)", cfg.year1.baseline_cost_year1, fmt_money_cell),
        ("With-system cost (AUD)", cfg.year1.with_system_cost_year1, fmt_money_cell),
        ("Savings (AUD)", cfg.year1.savings_year1, fmt_money_cell),
        ("Renewable penetration", cfg.year1.renewable_penetration_year1 / 100.0, fmt_pct),
        ("IRCR capacity (MW)", cfg.year1.ircr_capacity_mw, fmt_mw),
    ]
    row_i = 4
    for label, value, fmt in summary_rows:
        if fmt == "section":
            ws.cell(row=row_i, column=1, value=label).font = section_font
            ws.cell(row=row_i, column=1).fill = section_fill
            ws.cell(row=row_i, column=2).fill = section_fill
            ws.merge_cells(start_row=row_i, start_column=1, end_row=row_i, end_column=2)
        else:
            lc = ws.cell(row=row_i, column=1, value=label)
            vc = ws.cell(row=row_i, column=2, value=value)
            lc.font = label_font
            vc.font = value_font
            if fmt:
                vc.number_format = fmt
            vc.alignment = Alignment(horizontal="right")
            lc.border = bottom_border
            vc.border = bottom_border
        row_i += 1
    ws.column_dimensions["A"].width = 32
    ws.column_dimensions["B"].width = 20

    # ------------------------------------------------------------------
    # Sheet 2 — Cashflow model (years across columns)
    # ------------------------------------------------------------------
    cf = wb.create_sheet("Cashflow model")
    n_years = len(cfg.annual_kpi_by_year)

    # Discount factor stream
    discount_rate = 0.105
    # If we can derive it from the capex+cashflows + npv, do that; else default.
    # cfg has irr, but discount rate isn't in cfg. Use 0.105 default.
    discount_factors = [
        1.0 / ((1.0 + discount_rate) ** y) for y in range(n_years + 1)
    ]
    capex = float(cfg.capex_aud)

    def _row_volumes(getter, fmt: str) -> list[Any]:
        return [None] + [getter(k) for k in cfg.annual_kpi_by_year]

    sections: list[tuple[str, list[tuple[str, list[Any], str, str]]]] = [
        ("Energy volumes (MWh)", [
            ("Load (no system)",         _row_volumes(lambda k: k.load_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("Grid import",              _row_volumes(lambda k: k.grid_import_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("Renewable supplied",       _row_volumes(lambda k: k.renewable_supplied_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("Solar generated",          _row_volumes(lambda k: k.solar_generation_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("Solar exported",           _row_volumes(lambda k: k.solar_export_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("Solar absorbed",           _row_volumes(lambda k: k.solar_absorbed_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("BESS charge",              _row_volumes(lambda k: k.bess_charge_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
            ("BESS discharge",           _row_volumes(lambda k: k.bess_discharge_kwh / 1000.0, fmt_mwh), fmt_mwh, "sum"),
        ]),
        ("Performance", [
            ("Solar absorption %",       [None] + [
                (k.absorption_pct / 100.0 if k.absorption_pct is not None else None)
                for k in cfg.annual_kpi_by_year
            ], fmt_pct, "avg"),
            ("Renewable penetration %",  [None] + [
                k.penetration_pct / 100.0 for k in cfg.annual_kpi_by_year
            ], fmt_pct, "avg"),
            ("IRCR capacity (MW)",       _row_volumes(lambda k: k.ircr_capacity_mw, fmt_mw), fmt_mw, "avg"),
        ]),
        ("Costs (AUD)", [
            ("Baseline cost (no system)", _row_volumes(lambda k: k.baseline_cost_aud, fmt_money_cell), fmt_money_cell, "sum"),
            ("With-system cost",          _row_volumes(lambda k: k.with_system_cost_aud, fmt_money_cell), fmt_money_cell, "sum"),
            ("Savings vs baseline",       _row_volumes(lambda k: k.savings_aud, fmt_money_cell), fmt_money_cell, "sum"),
            ("Opex",                      _row_volumes(lambda k: -k.opex_aud, fmt_money_cell), fmt_money_cell, "sum"),
        ]),
    ]

    # Header row: Item | Year 0 | Year 1 | ... | Year N | Total
    cf.cell(row=1, column=1, value="Line item").font = header_font
    cf.cell(row=1, column=1).fill = header_fill
    cf.cell(row=1, column=1).alignment = Alignment(horizontal="left", vertical="center")
    for y in range(n_years + 1):
        c = cf.cell(row=1, column=2 + y, value=f"Year {y}")
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="right", vertical="center")
    total_col = 2 + n_years + 1
    c = cf.cell(row=1, column=total_col, value="Total")
    c.font = header_font
    c.fill = header_fill
    c.alignment = Alignment(horizontal="right", vertical="center")
    cf.row_dimensions[1].height = 22

    cur_row = 2
    for section_name, lines in sections:
        # Section header.
        sc = cf.cell(row=cur_row, column=1, value=section_name)
        sc.font = section_font
        for col in range(1, total_col + 1):
            cf.cell(row=cur_row, column=col).fill = section_fill
        cur_row += 1
        for label, values, fmt, aggr in lines:
            cf.cell(row=cur_row, column=1, value=label).font = label_font
            cf.cell(row=cur_row, column=1).alignment = Alignment(horizontal="left", indent=1)
            year_values: list[float] = []
            for y, v in enumerate(values):
                if v is None:
                    cf.cell(row=cur_row, column=2 + y).value = None
                    continue
                vc = cf.cell(row=cur_row, column=2 + y, value=float(v))
                vc.number_format = fmt
                vc.alignment = Alignment(horizontal="right")
                if isinstance(v, (int, float)):
                    year_values.append(float(v))
            if year_values:
                if aggr == "sum":
                    total = sum(year_values)
                elif aggr == "avg":
                    total = sum(year_values) / len(year_values)
                else:
                    total = sum(year_values)
                tc = cf.cell(row=cur_row, column=total_col, value=total)
                tc.font = label_bold
                tc.number_format = fmt
                tc.alignment = Alignment(horizontal="right")
            cur_row += 1
        cur_row += 1  # blank row between sections

    # ------ Cashflow section --------------------------------------------
    cf.cell(row=cur_row, column=1, value="Cashflow (AUD)").font = section_font
    for col in range(1, total_col + 1):
        cf.cell(row=cur_row, column=col).fill = section_fill
    cur_row += 1

    # Capex row: year 0 only.
    cf.cell(row=cur_row, column=1, value="Capex").font = label_font
    cf.cell(row=cur_row, column=2, value=-capex).number_format = fmt_money_cell
    cf.cell(row=cur_row, column=2).alignment = Alignment(horizontal="right")
    tc = cf.cell(row=cur_row, column=total_col, value=-capex)
    tc.font = label_bold
    tc.number_format = fmt_money_cell
    tc.alignment = Alignment(horizontal="right")
    cur_row += 1

    # Savings row (already in section above) — re-emit for cashflow tally clarity.
    # Net cashflow per year = savings - opex - any aug capex (encoded in cfg.cashflows)
    net_cf: list[float] = list(cfg.cashflows)  # length n_years + 1
    # Net cashflow row.
    cf.cell(row=cur_row, column=1, value="Net cashflow").font = label_bold
    for y, v in enumerate(net_cf):
        c = cf.cell(row=cur_row, column=2 + y, value=float(v))
        c.number_format = fmt_money_cell
        c.alignment = Alignment(horizontal="right")
        c.font = label_bold
    total = sum(net_cf)
    tc = cf.cell(row=cur_row, column=total_col, value=total)
    tc.font = label_bold
    tc.number_format = fmt_money_cell
    tc.alignment = Alignment(horizontal="right")
    cf.cell(row=cur_row, column=1).fill = brand_bg_fill
    for y in range(n_years + 1):
        cf.cell(row=cur_row, column=2 + y).fill = brand_bg_fill
    cf.cell(row=cur_row, column=total_col).fill = brand_bg_fill
    cur_row += 1

    # Cumulative cashflow.
    cf.cell(row=cur_row, column=1, value="Cumulative cashflow").font = label_font
    cum = 0.0
    for y, v in enumerate(net_cf):
        cum += v
        c = cf.cell(row=cur_row, column=2 + y, value=cum)
        c.number_format = fmt_money_cell
        c.alignment = Alignment(horizontal="right")
    cur_row += 1

    # Discount factor row.
    cf.cell(row=cur_row, column=1, value=f"Discount factor @ {discount_rate*100:.1f}%").font = muted_font
    for y, df in enumerate(discount_factors):
        c = cf.cell(row=cur_row, column=2 + y, value=df)
        c.number_format = "0.000"
        c.alignment = Alignment(horizontal="right")
        c.font = muted_font
    cur_row += 1

    # Discounted cashflow.
    cf.cell(row=cur_row, column=1, value="Discounted cashflow").font = label_font
    discounted_total = 0.0
    for y, (v, d) in enumerate(zip(net_cf, discount_factors)):
        dv = v * d
        discounted_total += dv
        c = cf.cell(row=cur_row, column=2 + y, value=dv)
        c.number_format = fmt_money_cell
        c.alignment = Alignment(horizontal="right")
    tc = cf.cell(row=cur_row, column=total_col, value=discounted_total)
    tc.font = label_bold
    tc.number_format = fmt_money_cell
    tc.alignment = Alignment(horizontal="right")
    cur_row += 1

    # Cumulative discounted (NPV walk).
    cf.cell(row=cur_row, column=1, value="Cumulative discounted (NPV)").font = label_bold
    cum_d = 0.0
    for y, (v, d) in enumerate(zip(net_cf, discount_factors)):
        cum_d += v * d
        c = cf.cell(row=cur_row, column=2 + y, value=cum_d)
        c.number_format = fmt_money_cell
        c.alignment = Alignment(horizontal="right")
        c.font = label_bold
    cur_row += 2

    # ------ Returns block ------------------------------------------------
    cf.cell(row=cur_row, column=1, value="Returns").font = section_font
    for col in range(1, total_col + 1):
        cf.cell(row=cur_row, column=col).fill = section_fill
    cur_row += 1

    returns_rows = [
        ("NPV (AUD)", cfg.npv_aud, fmt_money_cell),
        ("IRR", cfg.irr, fmt_pct),
        ("Payback (years)", cfg.payback_years, "0.0"),
        ("Discount rate", discount_rate, fmt_pct),
    ]
    for label, value, fmt in returns_rows:
        cf.cell(row=cur_row, column=1, value=label).font = label_font
        c = cf.cell(row=cur_row, column=2, value=value)
        if value is not None:
            c.number_format = fmt
        c.alignment = Alignment(horizontal="right")
        cur_row += 1

    # Column widths and freeze panes.
    cf.column_dimensions["A"].width = 32
    for y in range(n_years + 1):
        cf.column_dimensions[get_column_letter(2 + y)].width = 13
    cf.column_dimensions[get_column_letter(total_col)].width = 15
    cf.freeze_panes = "B2"  # freeze header row + label column

    # ------------------------------------------------------------------
    # Sheet 3 — Capex breakdown
    # ------------------------------------------------------------------
    cb = wb.create_sheet("Capex breakdown")
    cb.cell(row=1, column=1, value="Component").font = header_font
    cb.cell(row=1, column=1).fill = header_fill
    cb.cell(row=1, column=2, value="AUD").font = header_font
    cb.cell(row=1, column=2).fill = header_fill
    cb.cell(row=1, column=2).alignment = Alignment(horizontal="right")
    rownum = 2
    cap_breakdown = cfg.capex_breakdown or {}
    total_cap = 0.0
    pretty_keys = {
        "capex_solar": "Solar",
        "capex_bess_energy": "BESS (all-in $/kWh)",
        "capex_bos": "Balance of system",
        "discount_solar": "Solar STC discount",
        "discount_bess": "BESS STC discount",
        "year0_total": "Year-0 total",
    }
    for k, v in cap_breakdown.items():
        label = pretty_keys.get(k, k)
        is_total = k == "year0_total"
        lc = cb.cell(row=rownum, column=1, value=label)
        lc.font = label_bold if is_total else label_font
        vc = cb.cell(row=rownum, column=2, value=v)
        vc.number_format = fmt_money_cell
        vc.font = label_bold if is_total else value_font
        vc.alignment = Alignment(horizontal="right")
        if is_total:
            lc.fill = brand_bg_fill
            vc.fill = brand_bg_fill
            lc.border = bottom_border
            vc.border = bottom_border
        elif "discount" in k:
            vc.font = Font(name="Calibri", size=10, color=hex6(GOOD))  # green
        if not is_total:
            total_cap += float(v or 0.0)
        rownum += 1
    cb.column_dimensions["A"].width = 28
    cb.column_dimensions["B"].width = 18
    cb.freeze_panes = "A2"

    # ------------------------------------------------------------------
    # Sheet 4 — Cost breakdown (year-1 baseline vs scenario)
    # ------------------------------------------------------------------
    cbx = wb.create_sheet("Cost breakdown")
    grid_kwh = float(cfg.year1.grid_import_kwh.sum())
    baseline = dict(getattr(cfg.year1, "baseline_breakdown", {}) or {})
    withsys = dict(getattr(cfg.year1, "with_system_breakdown", {}) or {})

    headers = [
        "Component",
        "Baseline annual (AUD)",
        "Scenario annual (AUD)",
        "Savings (AUD)",
        "Baseline $/kWh of load",
        "Scenario $/kWh of grid import",
    ]
    for j, h in enumerate(headers, start=1):
        c = cbx.cell(row=1, column=j, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="left", vertical="center")
    cbx.row_dimensions[1].height = 22

    components = [
        ("Energy", "energy"),
        ("Greenpower", "renewable_product"),
        ("Network", "network"),
        ("Mandatory LGC", "lgc"),
        ("Mandatory STC", "stc"),
        ("Reserve capacity", "ircr"),
        ("AEMO essential system services (ancillary services)", "ess"),
        ("Market fees", "market_fees"),
        ("Losses uplift (informational)", "losses_uplift"),
        ("Export revenue (-)", "export_revenue"),
        ("TOTAL", "total"),
    ]
    fmt_per_kwh = '"$"#,##0.0000;[Red]("$"#,##0.0000);"—"'
    rownum = 2
    for label, key in components:
        is_total = (key == "total")
        b = baseline.get(key)
        w = withsys.get(key)
        sav = (b - w) if (b is not None and w is not None) else None
        bpk = (b / annual_load_kwh) if (annual_load_kwh > 0 and b is not None) else None
        wpk = (w / grid_kwh) if (grid_kwh > 0 and w is not None) else None
        cells = [
            (1, label, label_bold if is_total else label_font, None),
            (2, b, value_font, fmt_money_cell),
            (3, w, value_font, fmt_money_cell),
            (4, sav, value_font, fmt_money_cell),
            (5, bpk, value_font, fmt_per_kwh),
            (6, wpk, value_font, fmt_per_kwh),
        ]
        for col, val, fnt, numfmt in cells:
            c = cbx.cell(row=rownum, column=col, value=val)
            c.font = label_bold if is_total else fnt
            if numfmt and isinstance(val, (int, float)):
                c.number_format = numfmt
            if is_total:
                c.fill = brand_bg_fill
            c.alignment = Alignment(horizontal="left")
        rownum += 1
    cbx.column_dimensions["A"].width = 36
    for letter in ("B", "C", "D", "E", "F"):
        cbx.column_dimensions[letter].width = 22
    cbx.freeze_panes = "B2"

    # ------------------------------------------------------------------
    # Sheet 5 — Network tariff alternatives
    # ------------------------------------------------------------------
    ta = wb.create_sheet("Tariff alternatives")
    headers = [
        "Tariff", "Eligible", "Reason", "Annual network (AUD)",
        "$/kWh of load", "Chosen",
    ]
    for j, h in enumerate(headers, start=1):
        c = ta.cell(row=1, column=j, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="left", vertical="center")
    rownum = 2
    for t in (tariff_alternatives or []):
        priced = t.get("annual_aud") is not None
        per_kwh = (t["annual_aud"] / annual_load_kwh) if (priced and annual_load_kwh > 0) else None
        is_chosen = t["code"] == cfg.year1.tariff
        eligible_txt = "Yes" if t.get("eligible") else "No"
        row_cells = [
            (1, t["code"]),
            (2, eligible_txt),
            (3, t.get("reason", "")),
            (4, t["annual_aud"] if priced else None),
            (5, per_kwh),
            (6, "<-- chosen" if is_chosen else ""),
        ]
        for col, val in row_cells:
            c = ta.cell(row=rownum, column=col, value=val)
            c.alignment = Alignment(horizontal="left")
            c.font = label_bold if is_chosen else label_font
            if col == 4 and isinstance(val, (int, float)):
                c.number_format = fmt_money_cell
            if col == 5 and isinstance(val, (int, float)):
                c.number_format = fmt_per_kwh
            if col == 2:
                c.font = Font(
                    name="Calibri", size=10,
                    bold=is_chosen,
                    color=hex6(GOOD) if t.get("eligible") else hex6(BAD),
                )
        rownum += 1
    ta.column_dimensions["A"].width = 10
    ta.column_dimensions["B"].width = 11
    ta.column_dimensions["C"].width = 60
    ta.column_dimensions["D"].width = 22
    ta.column_dimensions["E"].width = 17
    ta.column_dimensions["F"].width = 14
    ta.freeze_panes = "A2"

    # ------------------------------------------------------------------
    # Developer overlay (stage-2) — appended only when present + feasible.
    # Stage-1 sheets above stay unchanged so the original economic and
    # electricity-quantity assumptions remain transparent.
    # ------------------------------------------------------------------
    dev_analysis = getattr(cfg, "developer", None)
    if dev_analysis is not None and getattr(dev_analysis, "feasible", False):
        _append_developer_sheets(
            wb=wb,
            cfg=cfg,
            dev_analysis=dev_analysis,
            styles=dict(
                header_font=header_font,
                section_font=section_font,
                label_font=label_font,
                label_bold=label_bold,
                value_font=value_font,
                muted_font=muted_font,
                header_fill=header_fill,
                section_fill=section_fill,
                brand_bg_fill=brand_bg_fill,
                bottom_border=bottom_border,
                fmt_money_cell=fmt_money_cell,
                fmt_pct=fmt_pct,
            ),
        )

    wb.save(path)


def _append_developer_sheets(
    *,
    wb,
    cfg,
    dev_analysis,
    styles: dict,
) -> None:
    """Append PPA_Sensitivity, Developer_CF_by_PPA, Debt_Schedule, Equity_CF_by_PPA.

    All four sheets sit AFTER the stage-1 sheets — stage-1 remains the
    transparent source of truth for the economic and electricity-quantity
    assumptions; stage-2 adds the developer's PPA pricing view on top.
    """
    from openpyxl.styles import Alignment
    from openpyxl.utils import get_column_letter

    header_font = styles["header_font"]
    section_font = styles["section_font"]
    label_font = styles["label_font"]
    label_bold = styles["label_bold"]
    value_font = styles["value_font"]
    muted_font = styles["muted_font"]
    header_fill = styles["header_fill"]
    section_fill = styles["section_fill"]
    brand_bg_fill = styles["brand_bg_fill"]
    bottom_border = styles["bottom_border"]
    fmt_money_cell = styles["fmt_money_cell"]
    fmt_pct = styles["fmt_pct"]
    fmt_pp_kwh = '"$"#,##0.0000;[Red]("$"#,##0.0000);"—"'
    fmt_pct_oneplace = '0.00%;[Red]-0.00%;"—"'

    n_points = len(dev_analysis.price_points)
    # PPA price points may be empty when feasible=False — caller guards that.

    # --- Sheet: PPA_Sensitivity (one row per price point) -----------------
    ss = wb.create_sheet("PPA_Sensitivity")
    headers = [
        "PPA $/kWh",
        "Equity IRR",
        "Year-1 equity yield",
        "Avg-life equity yield",
        "Developer Project IRR",
        "Year-1 customer savings",
        "% reduction in total elec cost",
        "Year-1 GreenPower cost",
        "Year-1 PPA paid by customer",
        "Year-1 rooftop rental (to landlord)",
        "Debt $",
        "Equity $",
        "LVR %",
    ]
    for j, h in enumerate(headers, start=1):
        c = ss.cell(row=1, column=j, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="left", vertical="center", wrap_text=True)
    ss.row_dimensions[1].height = 32

    def _to_frac(pct):
        return None if pct is None else float(pct) / 100.0

    for i, pp in enumerate(dev_analysis.price_points, start=2):
        ppa_y1 = pp.ppa_revenue_by_year[0] if pp.ppa_revenue_by_year else 0.0
        rent_y1 = pp.rooftop_rent_by_year[0] if pp.rooftop_rent_by_year else 0.0
        row = [
            (pp.ppa_price_per_kwh, fmt_pp_kwh),
            (_to_frac(pp.equity_irr_pct), fmt_pct_oneplace),
            (_to_frac(pp.year1_equity_yield_pct), fmt_pct_oneplace),
            (_to_frac(pp.avg_life_equity_yield_pct), fmt_pct_oneplace),
            (_to_frac(pp.investor_project_irr_pct), fmt_pct_oneplace),
            (pp.year1_customer_savings_aud, fmt_money_cell),
            (pp.pct_reduction_total_elec_cost, fmt_pct_oneplace),
            (pp.year1_greenpower_aud, fmt_money_cell),
            (ppa_y1, fmt_money_cell),
            (rent_y1, fmt_money_cell),
            (pp.debt_aud, fmt_money_cell),
            (pp.equity_aud, fmt_money_cell),
            (pp.lvr_pct / 100.0, fmt_pct_oneplace),
        ]
        for j, (val, fmt) in enumerate(row, start=1):
            c = ss.cell(row=i, column=j, value=val)
            c.font = value_font
            if fmt and isinstance(val, (int, float)):
                c.number_format = fmt
            c.alignment = Alignment(horizontal="right")

    ss.column_dimensions["A"].width = 12
    for letter in ("B", "C", "D", "E", "F", "G", "H", "I", "J", "K", "L", "M"):
        ss.column_dimensions[letter].width = 18
    ss.freeze_panes = "B2"

    # Bracket-bounds footer. ppa_min is the primary floor (INCLUDES rooftop
    # rental); the excl-rental floor is shown beside it for comparison.
    foot_row = n_points + 3
    ss.cell(row=foot_row, column=1, value="ppa_min (incl. rooftop rental)").font = muted_font
    ss.cell(row=foot_row, column=2, value=dev_analysis.ppa_min_per_kwh).number_format = fmt_pp_kwh
    ss.cell(row=foot_row + 1, column=1, value="ppa_min (excl. rooftop rental)").font = muted_font
    if dev_analysis.ppa_min_per_kwh_no_rent is not None:
        ss.cell(row=foot_row + 1, column=2,
                value=dev_analysis.ppa_min_per_kwh_no_rent).number_format = fmt_pp_kwh
    ss.cell(row=foot_row + 2, column=1, value="ppa_max").font = muted_font
    ss.cell(row=foot_row + 2, column=2, value=dev_analysis.ppa_max_per_kwh).number_format = fmt_pp_kwh
    ss.cell(
        row=foot_row + 3, column=1,
        value=(
            f"rooftop rental (yr-1): "
            f"{dev_analysis.rooftop_absorption_pct:.1f}% absorption → "
            f"${dev_analysis.rooftop_rent_rate_per_kwp:.2f}/kWp/yr"
        ),
    ).font = muted_font
    ss.cell(row=foot_row + 3, column=2,
            value=dev_analysis.rooftop_rent_year1_aud).number_format = fmt_money_cell

    # --- Common helper for the wide-by-PPA matrices ------------------------
    n_years = (
        len(dev_analysis.price_points[0].investor_project_cashflows) - 1
        if dev_analysis.price_points else 0
    )
    year_labels = ["Year 0 (capex)"] + [f"Year {y}" for y in range(1, n_years + 1)]

    def _write_year_matrix(
        sheet,
        title: str,
        sections: list[tuple[str, list[list[float]]]],
    ) -> None:
        """Write a wide-by-PPA-price matrix.

        Layout:
          A1: title; row 2: PPA price headers; row 3: sub-header "Year"
          col A from row 3 down: year labels (Year 0, Year 1, …)
          cols B..(B+n_points-1): per-PPA values
        Each section in ``sections`` is a (section_label, [series_per_pp])
        pair, where ``series_per_pp[i]`` is a list of length n_years+1 or
        n_years for price-point i.
        """
        sheet.cell(row=1, column=1, value=title).font = section_font
        # Row 2 — PPA price headers.
        sheet.cell(row=2, column=1, value="PPA $/kWh →").font = label_bold
        for i, pp in enumerate(dev_analysis.price_points):
            c = sheet.cell(row=2, column=2 + i, value=pp.ppa_price_per_kwh)
            c.font = header_font
            c.fill = header_fill
            c.number_format = fmt_pp_kwh
            c.alignment = Alignment(horizontal="right")
        # Row 3 — sub-header.
        sheet.cell(row=3, column=1, value="Year").font = label_bold
        sheet.cell(row=3, column=1).fill = section_fill
        for i in range(n_points):
            sheet.cell(row=3, column=2 + i).fill = section_fill
        cur = 4
        for section_label, series_per_pp in sections:
            # Section header row.
            sh = sheet.cell(row=cur, column=1, value=section_label)
            sh.font = section_font
            sh.fill = section_fill
            for i in range(n_points):
                sheet.cell(row=cur, column=2 + i).fill = section_fill
            cur += 1
            # Decide row count — match the longest series in this section.
            n_rows_block = max(len(s) for s in series_per_pp) if series_per_pp else 0
            for r in range(n_rows_block):
                sheet.cell(row=cur, column=1, value=year_labels[r] if r < len(year_labels) else f"Year {r}").font = label_font
                for i, series in enumerate(series_per_pp):
                    if r < len(series):
                        c = sheet.cell(row=cur, column=2 + i, value=float(series[r]))
                        c.font = value_font
                        c.number_format = fmt_money_cell
                        c.alignment = Alignment(horizontal="right")
                cur += 1
            cur += 1  # blank row between sections

        # Column widths.
        sheet.column_dimensions["A"].width = 22
        for i in range(n_points):
            sheet.column_dimensions[get_column_letter(2 + i)].width = 14
        sheet.freeze_panes = "B4"

    # --- Sheet: Developer_CF_by_PPA ---------------------------------------
    inv = wb.create_sheet("Developer_CF_by_PPA")
    inv_series = [pp.investor_project_cashflows for pp in dev_analysis.price_points]
    rev_series = [[0.0] + pp.ppa_revenue_by_year for pp in dev_analysis.price_points]
    amc_series = [[0.0] + [-x for x in pp.amc_by_year] for pp in dev_analysis.price_points]
    rent_series = [
        [0.0] + [-x for x in pp.rooftop_rent_by_year]
        for pp in dev_analysis.price_points
    ]
    sf_contrib_series = [
        [0.0] + [-x for x in pp.sinking_fund_contribution_by_year]
        for pp in dev_analysis.price_points
    ]
    repl_short_series = [
        [0.0] + [-x for x in pp.replacement_shortfall_by_year]
        for pp in dev_analysis.price_points
    ]
    # Year-0 capex+dev_fee is encoded in inv_cashflows[0] already; show it as a
    # separate "Capex + dev fee" section for transparency.
    capex_devfee_series = [[pp.investor_project_cashflows[0]] + [0.0] * n_years for pp in dev_analysis.price_points]
    # Stage-1 OPEX — same across all price points but easiest to broadcast.
    opex_series = [
        [0.0] + [-x for x in cfg.opex_by_year]
        for _ in dev_analysis.price_points
    ]
    cumulative_inv = [
        [sum(inv_cf[: i + 1]) for i in range(len(inv_cf))]
        for inv_cf in inv_series
    ]
    _write_year_matrix(
        inv,
        title="Developer Project cashflow by PPA price (post-fees, pre-debt)",
        sections=[
            ("Capex + dev fee", capex_devfee_series),
            ("PPA revenue (customer payments)", rev_series),
            ("Stage-1 OPEX", opex_series),
            ("AMC", amc_series),
            ("Rooftop rental (to landlord)", rent_series),
            ("Sinking-fund contribution", sf_contrib_series),
            ("Replacement shortfall", repl_short_series),
            ("Developer Project CF", inv_series),
            ("Cumulative Developer Project CF", cumulative_inv),
        ],
    )

    # --- Sheet: Debt_Schedule ---------------------------------------------
    dsched = dev_analysis.debt_schedule
    ds = wb.create_sheet("Debt_Schedule")
    ds.cell(row=1, column=1, value="Debt schedule").font = section_font
    ds.cell(row=2, column=1, value=f"Principal: ${dsched.principal:,.0f}").font = muted_font
    ds.cell(row=3, column=1, value=f"Rate: {dsched.rate_pct:.2f}%, tenor: {dsched.tenor_years}y, constant P+I").font = muted_font

    headers = ["Year", "Total payment", "Interest", "Principal repaid", "Closing balance"]
    for j, h in enumerate(headers, start=1):
        c = ds.cell(row=5, column=j, value=h)
        c.font = header_font
        c.fill = header_fill
        c.alignment = Alignment(horizontal="left")
    for y in range(dsched.n_years):
        r = 6 + y
        ds.cell(row=r, column=1, value=f"Year {y + 1}").font = label_font
        ds.cell(row=r, column=2, value=dsched.payment_by_year[y]).number_format = fmt_money_cell
        ds.cell(row=r, column=3, value=dsched.interest_by_year[y]).number_format = fmt_money_cell
        ds.cell(row=r, column=4, value=dsched.principal_repaid_by_year[y]).number_format = fmt_money_cell
        ds.cell(row=r, column=5, value=dsched.closing_balance_by_year[y]).number_format = fmt_money_cell
        for col in range(2, 6):
            ds.cell(row=r, column=col).alignment = Alignment(horizontal="right")
    # Total row.
    tr = 6 + dsched.n_years
    ds.cell(row=tr, column=1, value="TOTAL").font = label_bold
    ds.cell(row=tr, column=2, value=sum(dsched.payment_by_year)).number_format = fmt_money_cell
    ds.cell(row=tr, column=3, value=sum(dsched.interest_by_year)).number_format = fmt_money_cell
    ds.cell(row=tr, column=4, value=sum(dsched.principal_repaid_by_year)).number_format = fmt_money_cell
    for col in range(1, 6):
        ds.cell(row=tr, column=col).fill = brand_bg_fill
    ds.column_dimensions["A"].width = 12
    for letter in ("B", "C", "D", "E"):
        ds.column_dimensions[letter].width = 18
    ds.freeze_panes = "B6"

    # --- Sheet: Equity_CF_by_PPA -------------------------------------------
    eq = wb.create_sheet("Equity_CF_by_PPA")
    eq_series = [pp.equity_cashflows for pp in dev_analysis.price_points]
    debt_service = [
        [0.0] + [-p for p in pp.debt_service_cashflows[1:]]
        for pp in dev_analysis.price_points
    ]
    cumulative_eq = [
        [sum(e[: i + 1]) for i in range(len(e))] for e in eq_series
    ]
    _write_year_matrix(
        eq,
        title="Equity cashflow by PPA price (post-fees, post-debt-service)",
        sections=[
            ("Developer Project CF", inv_series),
            ("Debt service", debt_service),
            ("Equity CF", eq_series),
            ("Cumulative equity CF", cumulative_eq),
        ],
    )


def _daily_profile_kw(series: pd.Series) -> list[float]:
    """Average kW by 30-min slot of day. 48 points."""
    if series.empty:
        return [0.0] * 48
    s = series.copy()
    slot = s.index.hour * 2 + (s.index.minute >= 30).astype(int)
    # kWh per 30-min × 2 = avg kW over that interval.
    grouped = (s * 2.0).groupby(slot).mean()
    out = [0.0] * 48
    for k, v in grouped.items():
        if 0 <= int(k) < 48:
            out[int(k)] = float(v)
    return out


def _ldc_kw(series: pd.Series, n: int = 200) -> tuple[list[float], list[float]]:
    """Load-duration curve sampled to n points: (duration_pct, kw)."""
    if series.empty:
        return [], []
    kw = np.sort((series * 2.0).to_numpy())[::-1]
    total = len(kw)
    n = min(n, total)
    idx = np.linspace(0, total - 1, n).astype(int)
    duration_pct = [100.0 * i / max(total - 1, 1) for i in idx]
    return duration_pct, kw[idx].tolist()


def _pick_peak_month(load: pd.Series) -> int:
    """Return the calendar month (1-12) that contains the peak 30-min demand."""
    if load.empty:
        return 1
    return int(load.idxmax().month)


def _monthly_intervals(series: pd.Series, month: int) -> tuple[list[str], list[float]]:
    """30-min interval data for a single calendar month (kept for tests)."""
    if series.empty:
        return [], []
    mask = series.index.month == month
    sub = series[mask]
    if sub.empty:
        return [], []
    timestamps = [t.isoformat() for t in sub.index]
    kw = (sub * 2.0).round(2).tolist()
    return timestamps, kw


def _monthly_blocks(series: pd.Series) -> dict[str, dict[str, Any]]:
    """30-min kW values bucketed by calendar month.

    Returns ``{ "YYYY-MM": {"start_iso": "...", "kw": [...]}, ... }``. The
    timestamp for each entry is recoverable as ``start_iso + i * 30min``.
    """
    if series.empty:
        return {}
    out: dict[str, dict[str, Any]] = {}
    by_month = series.groupby([series.index.year, series.index.month])
    for (y, m), grp in by_month:
        key = f"{int(y):04d}-{int(m):02d}"
        out[key] = {
            "start_iso": grp.index.min().isoformat(),
            "kw": (grp * 2.0).round(3).tolist(),
        }
    return out


def _renewable_absorption(cfg) -> tuple[float, float, float, Optional[float]]:
    """(generated_mwh, exported_mwh, absorbed_mwh, absorption_pct) for one config.

    Absorbed = generated − exported (energy not pushed back to grid). The
    absorption % is None for zero-solar configs (no denominator).
    """
    generated = float(cfg.year1.annual_solar_generation_kwh)
    exported = float(cfg.year1.annual_solar_export_kwh)
    absorbed = max(0.0, generated - exported)
    pct: Optional[float] = (
        100.0 * absorbed / generated if generated > 1e-6 else None
    )
    return generated / 1000.0, exported / 1000.0, absorbed / 1000.0, pct


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def export_bundle(
    out_dir: Path | str,
    sweep_result,
    project_start: pd.Timestamp,
    calendar_map: pd.DataFrame | None = None,
    assumptions: Optional[dict[str, Any]] = None,
) -> dict[str, Path]:
    """Write CSV + HTML + PDF + per-config XLSX + calendar_map.csv (+ assumptions.json).

    The ``assumptions`` dict, when supplied, is written as ``assumptions.json``
    and rendered as a table in the HTML report. Use
    :func:`build_assumptions_block` to construct it from the standard config
    objects. A ``cashflows/<config_id>.xlsx`` file is written for every config
    so the HTML modal can offer a download.
    """
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    paths: dict[str, Path] = {}

    # --- Per-config XLSX cashflow models -----------------------------------
    cashflow_dir = out_dir / "cashflows"
    cashflow_dir.mkdir(exist_ok=True)
    xlsx_paths: dict[str, str] = {}
    annual_load_kwh = (
        float(sweep_result.year1_load.sum())
        if sweep_result.year1_load is not None else 0.0
    )
    sel = getattr(sweep_result, "tariff_selection", None)
    tariff_alternatives = []
    if sel is not None:
        for c in sel.candidates:
            tariff_alternatives.append({
                "code": c.code,
                "eligible": c.eligible,
                "reason": c.reason,
                "annual_aud": c.annual_aud,
            })
    for cfg in sweep_result.configs:
        cid = _safe_config_id(cfg.year1.config_id)
        try:
            xlsx_path = cashflow_dir / f"{cid}.xlsx"
            _write_cashflow_xlsx(
                xlsx_path, cfg, project_start,
                annual_load_kwh=annual_load_kwh,
                tariff_alternatives=tariff_alternatives,
            )
            xlsx_paths[cfg.year1.config_id] = f"cashflows/{cid}.xlsx"
        except Exception as exc:  # noqa: BLE001
            (cashflow_dir / f"{cid}.error.txt").write_text(str(exc), encoding="utf-8")
    if xlsx_paths:
        paths["cashflows_dir"] = cashflow_dir

    # --- CSV: annual_summary -------------------------------------------------
    rows = []
    for cfg in sweep_result.configs:
        grid_mwh, renew_mwh, total_mwh = _energy_breakdown(cfg)
        load_kwh = total_mwh * 1000.0
        grid_import_kwh_total = float(cfg.year1.grid_import_kwh.sum())
        # Net-export sites (existing on-site generation in the NEM12) have
        # negative load / negative grid_import. Dividing a non-zero $ cost
        # by a near-zero or negative denominator explodes — surface as
        # None so the CSV/HTML show "—" instead of a junk -1e14 value.
        avg_baseline = (
            cfg.year1.baseline_cost_year1 / load_kwh
            if load_kwh > 1.0 else None
        )
        avg_with = (
            cfg.year1.with_system_cost_year1 / grid_import_kwh_total
            if grid_import_kwh_total > 1.0 else None
        )
        gen_mwh, exp_mwh, absorbed_mwh, absorb_pct = _renewable_absorption(cfg)
        rows.append({
            "config_id": cfg.year1.config_id,
            "tariff": cfg.year1.tariff,
            "solar_dc_kw": round(cfg.year1.solar.dc_kw, 1),
            "bess_kwh": round(cfg.year1.bess.energy_kwh, 1),
            "bess_kw": round(cfg.year1.bess.power_kw, 1),
            "ircr_capacity_mw": round(cfg.year1.ircr_capacity_mw, 4),
            "grid_import_mwh": round(grid_mwh, 2),
            "renewable_supplied_mwh": round(renew_mwh, 2),
            "total_load_mwh": round(total_mwh, 2),
            "renewable_pct_year1": round(cfg.year1.renewable_penetration_year1, 1),
            "solar_generated_mwh": round(gen_mwh, 2),
            "solar_exported_mwh": round(exp_mwh, 2),
            "solar_absorbed_mwh": round(absorbed_mwh, 2),
            "solar_absorption_pct": round(absorb_pct, 1) if absorb_pct is not None else None,
            "baseline_cost_year1_aud": round(cfg.year1.baseline_cost_year1, 0),
            "with_system_cost_year1_aud": round(cfg.year1.with_system_cost_year1, 0),
            "savings_year1_aud": round(cfg.year1.savings_year1, 0),
            "avg_baseline_aud_per_kwh": (
                round(avg_baseline, 4) if avg_baseline is not None else None
            ),
            "avg_with_system_aud_per_kwh": (
                round(avg_with, 4) if avg_with is not None else None
            ),
            "capex_aud": round(cfg.capex_aud, 0),
            "npv_aud": round(cfg.npv_aud, 0),
            "irr_pct": round((cfg.irr or 0) * 100, 2) if cfg.irr is not None else None,
            "payback_years": (
                round(cfg.payback_years, 2) if cfg.payback_years is not None else None
            ),
            # Stage-2 developer overlay (None when stage-1 NPV <= 0 or
            # developer config absent).
            "dev_ppa_min_per_kwh": (
                round(cfg.developer.ppa_min_per_kwh, 4)
                if (cfg.developer is not None and cfg.developer.ppa_min_per_kwh is not None)
                else None
            ),
            "dev_ppa_max_per_kwh": (
                round(cfg.developer.ppa_max_per_kwh, 4)
                if (cfg.developer is not None and cfg.developer.ppa_max_per_kwh is not None)
                else None
            ),
            # PPA floor excluding the rooftop rental, for with/without comparison.
            "dev_ppa_min_no_rent_per_kwh": (
                round(cfg.developer.ppa_min_per_kwh_no_rent, 4)
                if (cfg.developer is not None
                    and getattr(cfg.developer, "ppa_min_per_kwh_no_rent", None) is not None)
                else None
            ),
            "dev_rooftop_rent_year1_aud": (
                round(cfg.developer.rooftop_rent_year1_aud, 0)
                if cfg.developer is not None else None
            ),
            "dev_rooftop_rent_rate_per_kwp": (
                round(cfg.developer.rooftop_rent_rate_per_kwp, 2)
                if cfg.developer is not None else None
            ),
            "dev_feasible": (
                bool(cfg.developer.feasible) if cfg.developer is not None else None
            ),
            # Detail level of the evaluation. "refined" = full 20-year
            # replay (precise). "rough" = year-1 + NPV proxy (fast scan).
            # "baseline" = the no-system reference cell.
            "detail": getattr(cfg, "detail", "refined"),
        })
    summary = pd.DataFrame(rows)
    p_csv = out_dir / "annual_summary.csv"
    summary.to_csv(p_csv, index=False)
    paths["csv"] = p_csv

    # --- assumptions.json (and assumptions.md) -------------------------------
    if assumptions is not None:
        p_aj = out_dir / "assumptions.json"
        p_aj.write_text(json.dumps(assumptions, indent=2, default=str), encoding="utf-8")
        paths["assumptions_json"] = p_aj
        p_am = out_dir / "assumptions.md"
        p_am.write_text(_render_assumptions_markdown(assumptions), encoding="utf-8")
        paths["assumptions_md"] = p_am

    # --- HTML ----------------------------------------------------------------
    p_html = out_dir / "report.html"
    drilldown = _build_drilldown_data(sweep_result, xlsx_paths)
    html = _render_html(sweep_result, project_start, summary, assumptions, drilldown)
    p_html.write_text(html, encoding="utf-8")
    paths["html"] = p_html

    # --- PDF -----------------------------------------------------------------
    p_pdf = out_dir / "report.pdf"
    try:
        _render_pdf(p_pdf, sweep_result, project_start, summary, assumptions)
        paths["pdf"] = p_pdf
    except Exception as exc:
        (out_dir / "pdf_error.txt").write_text(str(exc), encoding="utf-8")

    # --- calendar_map.csv ---------------------------------------------------
    if calendar_map is not None:
        p_map = out_dir / "calendar_map.csv"
        calendar_map.to_csv(p_map)
        paths["calendar_map"] = p_map

    return paths


# ---------------------------------------------------------------------------
# Assumptions
# ---------------------------------------------------------------------------


def build_assumptions_block(
    *,
    load_path: str | Path | None = None,
    load_metadata: Optional[dict[str, Any]] = None,
    site,
    finance,
    optimiser,
    cost_inputs,
    tariff: str,
    solar_profile_source: str = "synthetic",
    solar_annual_kwh_per_kw: float = 1650.0,
    extra: Optional[dict[str, Any]] = None,
    include_rt5_rt6: bool = True,
    exclude_demand_tariffs: bool = False,
) -> dict[str, Any]:
    """Build a single dict describing every assumption used for a run."""
    fin_d = asdict(finance) if is_dataclass(finance) else (
        finance.model_dump() if hasattr(finance, "model_dump") else dict(finance.__dict__)
    )
    opt_d = asdict(optimiser) if is_dataclass(optimiser) else (
        optimiser.model_dump() if hasattr(optimiser, "model_dump") else dict(optimiser.__dict__)
    )
    site_d = asdict(site) if is_dataclass(site) else (
        site.model_dump() if hasattr(site, "model_dump") else dict(site.__dict__)
    )

    # Cost-stack high-level summary (avoid dumping every FY rate).
    energy_mode = getattr(cost_inputs.energy_pricing, "mode", "—")
    tou_windows = []
    if cost_inputs.energy_pricing.tou_windows:
        for w in cost_inputs.energy_pricing.tou_windows:
            tou_windows.append({
                "name": w.name,
                "start": w.start_hhmm,
                "end": w.end_hhmm,
                "days": w.days_of_week,
            })

    # IRCR rates — surface every cap-year present in the YAML so readers
    # can see the RCP $/MW-year, TDL, Total and SRCC% that drive the
    # IRCR cost (the by-cap-year breakdown is the bit most reviewers ask
    # about and was previously buried in the drill-down).
    ircr_rates: list[dict] = []
    try:
        rcp_map = cost_inputs.ircr.rcp_dollars_per_mw_year_cap.by_cap_year_end or {}
        tdl_map = cost_inputs.ircr.tdl_ratio_cap.by_cap_year_end or {}
        total_map = cost_inputs.ircr.total_ratio_cap.by_cap_year_end or {}
        srcc_map = cost_inputs.ircr.srcc_pct_cap.by_cap_year_end or {}
        for cy in sorted(rcp_map.keys()):
            ircr_rates.append({
                "cap_year_end": int(cy),
                "rcp_aud_per_mw_year": float(rcp_map.get(cy, 0.0)),
                "tdl": float(tdl_map.get(cy, 0.0)),
                "total": float(total_map.get(cy, 0.0)),
                "srcc_pct": float(srcc_map.get(cy, 0.0)),
            })
    except (AttributeError, TypeError):
        pass

    # Base-year headline prices for the assumptions card. "Base" = earliest
    # tabulated forecast year in each series; escalation carries them forward.
    def _base_kv(series_dict):
        if not series_dict:
            return (None, None)
        y = min(series_dict)
        return (int(y), float(series_dict[y]))

    # Energy $/MWh — per TOU window (base FY), or the flat rate.
    energy_prices: list[dict] = []
    ep = cost_inputs.energy_pricing
    if ep.tou_windows:
        for w in ep.tou_windows:
            yr, val = _base_kv(w.rate_fy.by_fy_end)
            energy_prices.append({
                "name": w.name,
                "base_fy_end": yr,
                "rate_per_mwh": val,
                "escalation_pct": w.rate_fy.escalation_rate_pct,
            })
    elif ep.flat_rate_fy:
        yr, val = _base_kv(ep.flat_rate_fy.by_fy_end)
        energy_prices.append({
            "name": "flat", "base_fy_end": yr, "rate_per_mwh": val,
            "escalation_pct": ep.flat_rate_fy.escalation_rate_pct,
        })

    lgc_yr, lgc_val = _base_kv(cost_inputs.lgc.spot_price_cy.by_cy)
    _, lgc_rpp = _base_kv(cost_inputs.lgc.rpp_pct_cy.by_cy)
    stc_yr, stc_val = _base_kv(cost_inputs.stc.spot_price_cy.by_cy)
    _, stc_stp = _base_kv(cost_inputs.stc.stp_pct_cy.by_cy)

    gp = cost_inputs.renewable_product
    gp_premium_mwh = gp_esc = None
    if gp and gp.premium_per_mwh_fy:
        _, gp_premium_mwh = _base_kv(gp.premium_per_mwh_fy.by_fy_end)
        gp_esc = gp.premium_per_mwh_fy.escalation_rate_pct

    cost_summary = {
        "energy_mode": energy_mode,
        "energy_tou_windows": tou_windows,
        "energy_prices": energy_prices,
        "lgc": {"unit": "$/MWh × RPP%", "phaseout_year": None},
        "lgc_price": {
            "per_certificate": lgc_val, "base_cy": lgc_yr, "rpp_pct": lgc_rpp,
        },
        "stc": {"phaseout_year": cost_inputs.stc.phaseout_year},
        "stc_price": {
            "per_certificate": stc_val, "base_cy": stc_yr, "stp_pct": stc_stp,
        },
        "greenpower": {
            "mode": gp.mode if gp else "none",
            "premium_per_mwh": gp_premium_mwh,
            "premium_per_kwh": (
                gp_premium_mwh / 1000.0 if gp_premium_mwh is not None else None
            ),
            "escalation_pct": gp_esc,
        },
        "ircr_mode": cost_inputs.ircr.mode,
        "ircr_window_proxy_top_n": cost_inputs.ircr.window_proxy_top_n,
        "ircr_window_start": cost_inputs.ircr.window_proxy_override_start_hour or "17:00",
        "ircr_window_end": cost_inputs.ircr.window_proxy_override_end_hour or "19:00",
        "ircr_rates_by_cap_year": ircr_rates,
        "losses_apply_dlf_tlf": cost_inputs.losses.apply_dlf_tlf_to_volumetric,
        "renewable_product": (
            cost_inputs.renewable_product.mode
            if cost_inputs.renewable_product else "none"
        ),
        # Sensitivity scalar (1.0 = base case). Surfaced here so a reviewer
        # can immediately see whether the report was run with a stress on
        # grid-import costs.
        "grid_import_cost_multiplier": float(
            getattr(cost_inputs, "grid_import_cost_multiplier", 1.0) or 1.0
        ),
    }

    # Standard system assumptions pulled out of the cost-stack YAML — separate
    # card so users can read the headline knobs without scanning the full block.
    system_assumptions = getattr(cost_inputs, "system_assumptions", None)

    block = {
        "tool": {
            "package": "wem_solar_bess_optimiser",
            "version": __version__,
            "active_price_list_fy": ACTIVE_FY_PRICE_LIST,
            "generated_at": datetime.now().isoformat(timespec="seconds"),
        },
        "load": {
            "path": str(load_path) if load_path else None,
            **(load_metadata or {}),
        },
        "tariff": {
            "chosen": tariff,
            "selection": "auto (cheapest eligible non-residential)",
            "rt5_rt6_metered_demand_in_envelope": bool(include_rt5_rt6),
            "demand_tariffs_excluded": bool(exclude_demand_tariffs),
        },
        "site": site_d,
        "solar_profile": {
            "source": solar_profile_source,
            "annual_kwh_per_kw": solar_annual_kwh_per_kw,
        },
        "finance": fin_d,
        "optimiser": opt_d,
        "cost_stack_summary": cost_summary,
        "system_assumptions": system_assumptions or {},
    }
    if extra:
        block["extra"] = extra
    return block


def _render_assumptions_markdown(a: dict[str, Any]) -> str:
    lines = ["# Run assumptions", ""]

    def section(title: str, payload: dict[str, Any] | list[Any]) -> None:
        lines.append(f"## {title}")
        if isinstance(payload, dict):
            for k, v in payload.items():
                if isinstance(v, (dict, list)):
                    lines.append(f"- **{k}**: `{json.dumps(v, default=str)}`")
                else:
                    lines.append(f"- **{k}**: {v}")
        else:
            lines.append(f"```\n{json.dumps(payload, indent=2, default=str)}\n```")
        lines.append("")

    for title, key in (
        ("Tool", "tool"),
        ("Load", "load"),
        ("Tariff", "tariff"),
        ("Site", "site"),
        ("Solar profile", "solar_profile"),
        ("Finance", "finance"),
        ("Optimiser sweep", "optimiser"),
        ("Cost stack", "cost_stack_summary"),
    ):
        if key in a:
            section(title, a[key])
    if "extra" in a:
        section("Other", a["extra"])
    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Pretty CSV → HTML
# ---------------------------------------------------------------------------


_NUMERIC_COL_FORMATTERS = {
    # money
    "baseline_cost_year1_aud": lambda v: f"${v:,.0f}",
    "with_system_cost_year1_aud": lambda v: f"${v:,.0f}",
    "savings_year1_aud": lambda v: f"${v:,.0f}",
    "capex_aud": lambda v: f"${v:,.0f}",
    "npv_aud": lambda v: f"${v:,.0f}",
    "avg_baseline_aud_per_kwh": lambda v: f"${v:.4f}",
    "avg_with_system_aud_per_kwh": lambda v: f"${v:.4f}",
    # energy
    "grid_import_mwh": lambda v: f"{v:,.1f} MWh",
    "renewable_supplied_mwh": lambda v: f"{v:,.1f} MWh",
    "total_load_mwh": lambda v: f"{v:,.1f} MWh",
    "solar_generated_mwh": lambda v: f"{v:,.1f} MWh",
    "solar_exported_mwh": lambda v: f"{v:,.1f} MWh",
    "solar_absorbed_mwh": lambda v: f"{v:,.1f} MWh",
    "solar_absorption_pct": lambda v: f"{v:.1f}%",
    "solar_dc_kw": lambda v: f"{v:,.0f}",
    "bess_kwh": lambda v: f"{v:,.0f}",
    "bess_kw": lambda v: f"{v:,.0f}",
    "ircr_capacity_mw": lambda v: f"{v:.3f} MW",
    # %
    "renewable_pct_year1": lambda v: f"{v:.1f}%",
    "irr_pct": lambda v: f"{v:.1f}%",
    "payback_years": lambda v: f"{v:.1f} yr",
    # stage-2 developer overlay
    "dev_ppa_min_per_kwh": lambda v: f"${v:.4f}/kWh",
    "dev_ppa_max_per_kwh": lambda v: f"${v:.4f}/kWh",
    "dev_feasible": lambda v: "Yes" if v in (True, "True", 1) else ("No" if v in (False, "False", 0) else "—"),
}


_PRETTY_HEADER_NAMES = {
    "config_id": "Config",
    "tariff": "WP network tariff",
    "solar_dc_kw": "Solar kW DC",
    "bess_kwh": "BESS kWh",
    "bess_kw": "BESS kW",
    "ircr_capacity_mw": "IRCR (MW)",
    "grid_import_mwh": "Grid import",
    "renewable_supplied_mwh": "Renewable supplied",
    "total_load_mwh": "Total load (check)",
    "solar_generated_mwh": "Solar generated",
    "solar_exported_mwh": "Solar exported",
    "solar_absorbed_mwh": "Solar absorbed",
    "solar_absorption_pct": "Absorption %",
    "baseline_cost_year1_aud": "Baseline yr-1",
    "with_system_cost_year1_aud": "With-system yr-1",
    "savings_year1_aud": "Savings yr-1",
    "avg_baseline_aud_per_kwh": "Avg baseline $/kWh",
    "avg_with_system_aud_per_kwh": "Avg w/sys $/kWh",
    "renewable_pct_year1": "Renewable %",
    "capex_aud": "Capex",
    "npv_aud": "NPV",
    # The "Self-funded" qualifier makes it obvious this is the stage-1
    # customer-perspective IRR — distinct from the stage-2 Developer
    # Project IRR surfaced in the developer overlay modal.
    "irr_pct": "Self-funded IRR",
    "payback_years": "Payback",
    # Stage-2 developer overlay (one row per config).
    "dev_ppa_min_per_kwh": "Dev. PPA min",
    "dev_ppa_max_per_kwh": "Dev. PPA max",
    "dev_feasible": "Dev. feasible?",
    # Tells the reader whether this cell was scanned (rough) or fully
    # evaluated (refined). Surfaced as a badge in HTML.
    "detail": "Detail",
}


def _fmt_summary_html(
    summary: pd.DataFrame,
    *,
    default_sort: str = "irr_pct",
    discount_rate_pct: float | None = None,
) -> str:
    """Render the sweep summary as an interactive sortable HTML table.

    Numeric values are pre-formatted for display but each cell carries a
    ``data-value`` attribute with the raw number so the table can be re-sorted
    by clicking a column header (handled in JS by ``_SORT_SCRIPT``).

    The default render order is ``default_sort`` descending (with None values
    pushed to the bottom). For string columns the natural sort order is used.
    """
    df = summary.copy()

    # Separate the no-renewables baseline from the sweep so it can be pinned
    # to the top of the table regardless of the active sort.
    is_baseline = pd.Series(False, index=df.index)
    if "solar_dc_kw" in df.columns and "bess_kwh" in df.columns:
        is_baseline = (df["solar_dc_kw"].fillna(0) < 1) & (df["bess_kwh"].fillna(0) < 1)
    baseline_df = df[is_baseline].copy()
    sweep_df = df[~is_baseline].copy()

    # Default sort: NaN values to the bottom, otherwise descending.
    if default_sort in sweep_df.columns:
        sweep_df = sweep_df.sort_values(
            default_sort, ascending=False, kind="stable", na_position="last",
        )

    # PPA floor/ceiling live in the developer drill-down modal (full
    # pricing sensitivity table per cell). Surfacing them in the main
    # summary alongside ``dev_feasible`` is redundant — the viable cells
    # would show the same numbers twice, and the non-viable cells just
    # show "—". CSV still carries the columns for downstream tooling.
    hidden = {"dev_ppa_min_per_kwh", "dev_ppa_max_per_kwh"}
    columns = [c for c in df.columns if c not in hidden]
    head_cells = []
    for col in columns:
        label = _PRETTY_HEADER_NAMES.get(col, col)
        # Inject the discount rate next to the NPV column header so the
        # disclosure travels with the number rather than living in a footnote.
        if col == "npv_aud" and discount_rate_pct is not None:
            label = f"NPV @ {discount_rate_pct:.1f}%"
        head_cells.append(
            f"<th data-col='{col}' role='button' tabindex='0' "
            f"title='click to sort'>{label}<span class='sort-ind'></span></th>"
        )
    head_cells.append("<th data-col='_actions' title='details'>Details</th>")
    head_cells.append("<th data-col='_costs' title='cost breakdown'>Cost</th>")
    head_row = f"<tr>{''.join(head_cells)}</tr>"

    def _row_html(row: pd.Series, pinned: bool = False) -> str:
        cells: list[str] = []
        for col in columns:
            v = row[col]
            fmt = _NUMERIC_COL_FORMATTERS.get(col)
            if col == "detail":
                # Render the rough/refined/baseline tag as a colour-coded badge
                # rather than raw text so the reader can scan the table for
                # which numbers are precise vs estimated.
                tag = str(v) if pd.notna(v) else "refined"
                label = {
                    "refined": "Full",
                    "rough": "Quick",
                    "baseline": "Baseline",
                }.get(tag, tag)
                cells.append(
                    f"<td data-value='{tag}'><span class='detail-badge "
                    f"detail-{tag}' title='{tag}'>{label}</span></td>"
                )
                continue
            if pd.isna(v):
                # Solar absorption is undefined when there's no generation —
                # call that out as N/A rather than a generic em-dash.
                placeholder = "N/A" if col == "solar_absorption_pct" else "—"
                cells.append(f"<td data-value=''>{placeholder}</td>")
                continue
            display = fmt(v) if fmt else str(v)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                data_val = f"{float(v)}"
            else:
                data_val = str(v)
            cells.append(f"<td data-value='{data_val}'>{display}</td>")
        cfg_id = row.get("config_id", "")
        cells.append(
            f"<td data-value=''><button class='drill-btn' type='button' "
            f"data-config='{cfg_id}'>View</button></td>"
        )
        cells.append(
            f"<td data-value=''><button class='drill-btn cost-btn' type='button' "
            f"data-config-cost='{cfg_id}'>Cost</button></td>"
        )
        classes = "drillable"
        attrs = f"data-config='{cfg_id}'"
        if pinned:
            classes += " baseline-row"
            attrs += " data-pinned='true'"
        return f"<tr {attrs} class='{classes}'>{''.join(cells)}</tr>"

    body_rows = [_row_html(row, pinned=True) for _, row in baseline_df.iterrows()]
    body_rows += [_row_html(row) for _, row in sweep_df.iterrows()]

    return (
        f"<table class='summary' data-default-sort='{default_sort}'>"
        f"<thead>{head_row}</thead>"
        f"<tbody>{''.join(body_rows)}</tbody>"
        f"</table>"
    )


# ---------------------------------------------------------------------------
# HTML report
# ---------------------------------------------------------------------------


def _serialise_ircr_breakdown(meth: dict | None) -> dict:
    """Flatten the IRCR methodology dict for the HTML drill-down.

    The breakdown is keyed by capacity-year end (e.g. 2026) and shows the
    intervals that fed the median, plus the rates that scaled it to AUD.
    """
    if not meth or "by_cap_year" not in meth:
        return {}
    cap_years = []
    for cy, info in sorted(meth.get("by_cap_year", {}).items()):
        cap_years.append({
            "cap_year": int(cy),
            "n_intervals": int(info.get("n_intervals", 0)),
            "median_mw": float(info.get("median_mw", 0.0)),
            "tdl": float(info.get("tdl", 0.0)),
            "total": float(info.get("total", 0.0)),
            "srcc_pct": float(info.get("srcc_pct", 0.0)),
            "rcp_per_mw_year": float(info.get("rcp", 0.0)),
            "capacity_mw": float(info.get("capacity_mw", 0.0)),
            "annual_cost_aud": float(info.get("annual_cost_aud", 0.0)),
            "window": info.get("window", ""),
            "intervals": list(info.get("peak_intervals", [])),
        })
    return {"mode": meth.get("mode", ""), "by_cap_year": cap_years}


def _serialise_developer(dev) -> Optional[dict[str, Any]]:
    """Serialise a DeveloperAnalysis for the HTML drilldown JSON.

    Returns None when no developer overlay is attached (i.e. stage-1 NPV
    was non-positive or the developer config was disabled). The full
    per-price-point cashflow arrays are included inline so the detail
    modal can render bar charts without an extra fetch.
    """
    if dev is None:
        return None
    return {
        "feasible": bool(dev.feasible),
        "ppa_min_per_kwh": dev.ppa_min_per_kwh,
        "ppa_min_per_kwh_no_rent": getattr(dev, "ppa_min_per_kwh_no_rent", None),
        "ppa_max_per_kwh": dev.ppa_max_per_kwh,
        "rooftop_rent_year1_aud": getattr(dev, "rooftop_rent_year1_aud", 0.0),
        "rooftop_rent_rate_per_kwp": getattr(dev, "rooftop_rent_rate_per_kwp", 0.0),
        "rooftop_absorption_pct": getattr(dev, "rooftop_absorption_pct", 0.0),
        "notes": list(dev.notes or []),
        "replacement_years": list(dev.replacement_years or []),
        "debt_schedule": {
            "principal": dev.debt_schedule.principal,
            "rate_pct": dev.debt_schedule.rate_pct,
            "tenor_years": dev.debt_schedule.tenor_years,
            "payment_by_year": list(dev.debt_schedule.payment_by_year),
            "interest_by_year": list(dev.debt_schedule.interest_by_year),
            "principal_repaid_by_year": list(dev.debt_schedule.principal_repaid_by_year),
            "closing_balance_by_year": list(dev.debt_schedule.closing_balance_by_year),
        } if dev.debt_schedule is not None else None,
        "price_points": [
            {
                "ppa_price_per_kwh": pp.ppa_price_per_kwh,
                "equity_irr_pct": pp.equity_irr_pct,
                "year1_equity_yield_pct": pp.year1_equity_yield_pct,
                "avg_life_equity_yield_pct": pp.avg_life_equity_yield_pct,
                "investor_project_irr_pct": pp.investor_project_irr_pct,
                "year1_customer_savings_aud": pp.year1_customer_savings_aud,
                "pct_reduction_total_elec_cost": pp.pct_reduction_total_elec_cost,
                "year1_greenpower_aud": pp.year1_greenpower_aud,
                "dev_fee_aud": pp.dev_fee_aud,
                "dev_fee_pct_of_capex": pp.dev_fee_pct_of_capex,
                "amc_year1_aud": pp.amc_year1_aud,
                "amc_pct_of_capex_per_year": pp.amc_pct_of_capex_per_year,
                "debt_aud": pp.debt_aud,
                "equity_aud": pp.equity_aud,
                "lvr_pct": pp.lvr_pct,
                "investor_project_cashflows": list(pp.investor_project_cashflows),
                "debt_service_cashflows": list(pp.debt_service_cashflows),
                "equity_cashflows": list(pp.equity_cashflows),
                "ppa_revenue_by_year": list(pp.ppa_revenue_by_year),
                "amc_by_year": list(pp.amc_by_year),
                "rooftop_rent_by_year": list(pp.rooftop_rent_by_year),
                "sinking_fund_contribution_by_year": list(pp.sinking_fund_contribution_by_year),
                "sinking_fund_balance_by_year": list(pp.sinking_fund_balance_by_year),
                "replacement_gross_capex_by_year": list(pp.replacement_gross_capex_by_year),
                "replacement_shortfall_by_year": list(pp.replacement_shortfall_by_year),
            }
            for pp in (dev.price_points or [])
        ],
    }


def _build_drilldown_data(sweep_result, xlsx_paths: dict[str, str]) -> dict[str, Any]:
    """Build per-config drill-down payload for the HTML modal.

    Includes annual KPIs, daily-average profile (with vs without renewables),
    and a load-duration curve sampled to 200 points.
    """
    out: dict[str, Any] = {"configs": {}}
    year1_load = sweep_result.year1_load
    peak_month_key = ""
    load_monthly: dict[str, dict[str, Any]] = {}
    if year1_load is not None:
        load_daily = _daily_profile_kw(year1_load)
        ldc_pct, ldc_kw = _ldc_kw(year1_load)
        # All months present in the load.
        load_monthly = _monthly_blocks(year1_load)
        # Identify the month containing the absolute peak.
        peak_ts = year1_load.idxmax()
        peak_month_key = f"{peak_ts.year:04d}-{peak_ts.month:02d}"
    else:
        load_daily, ldc_pct, ldc_kw = [], [], []

    for cfg in sweep_result.configs:
        gi = cfg.year1.grid_import_kwh
        daily_with = _daily_profile_kw(gi)
        ldc_pct_w, ldc_kw_w = _ldc_kw(gi)
        # kW per month for this config — JSON shape:
        # {"YYYY-MM": [kw, kw, ...]}. The matching timestamps come from
        # the shared load_monthly block so we don't duplicate them.
        gi_monthly = _monthly_blocks(gi)
        monthly_grid_kw_by_month = {k: v["kw"] for k, v in gi_monthly.items()}
        # Export to grid (drawn below the axis on the stacked chart).
        ge_monthly = _monthly_blocks(cfg.year1.grid_export_kwh)
        monthly_export_kw_by_month = {k: v["kw"] for k, v in ge_monthly.items()}
        # BESS interval series — per-month for the dispatch drill-down.
        # Charge/discharge in kW (kWh × 2); SoC in kWh (state at end of interval).
        bess_charge_monthly = _monthly_blocks(cfg.year1.bess_charge_kwh)
        bess_discharge_monthly = _monthly_blocks(cfg.year1.bess_discharge_kwh)
        monthly_bess_charge_kw_by_month = {
            k: v["kw"] for k, v in bess_charge_monthly.items()
        }
        monthly_bess_discharge_kw_by_month = {
            k: v["kw"] for k, v in bess_discharge_monthly.items()
        }
        # SoC is a state (kWh), not a flow — use raw 30-min values not kW.
        bess_soc_kwh_by_month: dict[str, list[float]] = {}
        if not cfg.year1.bess_soc_kwh.empty:
            for k, sub in cfg.year1.bess_soc_kwh.groupby(
                cfg.year1.bess_soc_kwh.index.strftime("%Y-%m")
            ):
                bess_soc_kwh_by_month[k] = [float(v) for v in sub.values]
        annual = []
        for k in cfg.annual_kpi_by_year:
            annual.append({
                "year": k.year,
                "load_mwh": k.load_kwh / 1000.0,
                "grid_import_mwh": k.grid_import_kwh / 1000.0,
                "grid_export_mwh": k.grid_export_kwh / 1000.0,
                "solar_generation_mwh": k.solar_generation_kwh / 1000.0,
                "solar_exported_mwh": k.solar_export_kwh / 1000.0,
                "solar_absorbed_mwh": k.solar_absorbed_kwh / 1000.0,
                "bess_charge_mwh": k.bess_charge_kwh / 1000.0,
                "bess_discharge_mwh": k.bess_discharge_kwh / 1000.0,
                "renewable_supplied_mwh": k.renewable_supplied_kwh / 1000.0,
                "absorption_pct": k.absorption_pct,
                "penetration_pct": k.penetration_pct,
                "ircr_mw": k.ircr_capacity_mw,
                "baseline_aud": k.baseline_cost_aud,
                "with_system_aud": k.with_system_cost_aud,
                "savings_aud": k.savings_aud,
                "opex_aud": k.opex_aud,
                "cashflow_aud": k.cashflow_aud,
            })
        out["configs"][cfg.year1.config_id] = {
            "config_id": cfg.year1.config_id,
            "label": (
                f"{cfg.year1.solar.dc_kw:,.0f} kW solar + "
                f"{cfg.year1.bess.energy_kwh:,.0f} kWh BESS "
                f"({cfg.year1.tariff or '—'})"
            ),
            "tariff": cfg.year1.tariff,
            "capex_aud": cfg.capex_aud,
            "capex_breakdown": cfg.capex_breakdown,
            "npv_aud": cfg.npv_aud,
            "irr_pct": cfg.irr * 100 if cfg.irr is not None else None,
            "payback_years": cfg.payback_years,
            "cashflow_stream": cfg.cashflows,
            "annual": annual,
            "daily_with_renewables_kw": daily_with,
            "ldc_with_renewables_kw": ldc_kw_w,
            "ldc_with_renewables_pct": ldc_pct_w,
            "monthly_grid_kw_by_month": monthly_grid_kw_by_month,
            "monthly_export_kw_by_month": monthly_export_kw_by_month,
            "monthly_bess_charge_kw_by_month": monthly_bess_charge_kw_by_month,
            "monthly_bess_discharge_kw_by_month": monthly_bess_discharge_kw_by_month,
            "monthly_bess_soc_kwh_by_month": bess_soc_kwh_by_month,
            "baseline_breakdown_aud": dict(cfg.year1.baseline_breakdown or {}),
            "with_system_breakdown_aud": dict(cfg.year1.with_system_breakdown or {}),
            "ircr_breakdown": _serialise_ircr_breakdown(cfg.year1.ircr_breakdown),
            "year1_grid_import_kwh": float(cfg.year1.grid_import_kwh.sum()),
            "xlsx_path": xlsx_paths.get(cfg.year1.config_id),
            "developer": _serialise_developer(getattr(cfg, "developer", None)),
        }
    out["original_load_daily_kw"] = load_daily
    out["original_load_ldc_kw"] = ldc_kw
    out["original_load_ldc_pct"] = ldc_pct
    out["load_monthly_by_month"] = load_monthly  # {YYYY-MM: {start_iso, kw[]}}
    out["available_months"] = sorted(load_monthly.keys())
    out["peak_month_key"] = peak_month_key
    out["annual_load_kwh"] = (
        float(sweep_result.year1_load.sum()) if year1_load is not None else 0.0
    )
    # Tariff alternatives at the site (network cost only, computed once).
    sel = getattr(sweep_result, "tariff_selection", None)
    if sel is not None:
        alt = []
        for c in sel.candidates:
            alt.append({
                "code": c.code,
                "eligible": c.eligible,
                "reason": c.reason,
                "annual_aud": c.annual_aud,
            })
        out["tariff_alternatives"] = alt
        out["tariff_chosen"] = sel.chosen
        out["tariff_selection_flags"] = {
            "include_rt5_rt6": bool(getattr(sel, "include_rt5_rt6", True)),
            "exclude_demand_tariffs": bool(getattr(sel, "exclude_demand_tariffs", False)),
        }
    return out


_COST_MODAL_HTML = """
<div id='cost-modal' class='modal-overlay' hidden>
  <div class='modal'>
    <div class='modal-header'>
      <h3 id='cost-modal-title'>Cost breakdown</h3>
      <button id='cost-modal-close' aria-label='Close' type='button'>&times;</button>
    </div>
    <div class='modal-body'>
      <h4>Year-1 grid-import cost stack — scenario vs no-renewables baseline</h4>
      <p class='note' id='cost-modal-blurb'></p>
      <div class='table-scroll'>
        <table class='summary' id='cost-breakdown-table'>
          <thead><tr>
            <th>Component</th>
            <th>Baseline annual $</th>
            <th>Scenario annual $</th>
            <th>Savings $</th>
            <th>Baseline $/kWh of load</th>
            <th>Scenario $/kWh of grid import</th>
          </tr></thead>
          <tbody></tbody>
        </table>
      </div>

      <h4>Western Power network tariff alternatives</h4>
      <p class='note'>Annual <b>network</b> cost only (energy / IRCR / ESS / fees are tariff-independent). Tariffs flagged as ineligible give the disqualifying reason.</p>
      <p class='note' id='tariff-alts-flags' style='font-style:italic;'></p>
      <div class='table-scroll'>
        <table class='summary' id='tariff-alts-table'>
          <thead><tr>
            <th>Tariff</th>
            <th>Eligibility</th>
            <th>Reason</th>
            <th>Annual network $</th>
            <th>$/kWh of load</th>
          </tr></thead>
          <tbody></tbody>
        </table>
      </div>
    </div>
  </div>
</div>
"""


_MODAL_HTML_TEMPLATE = """
<div id='cfg-modal' class='modal-overlay' hidden>
  <div class='modal'>
    <div class='modal-header'>
      <h3 id='modal-title'>Configuration</h3>
      <button id='modal-close' aria-label='Close' type='button'>&times;</button>
    </div>
    <div class='modal-body'>
      <div class='modal-kpis' id='modal-kpis'></div>

      <div id='developer-launch' class='developer-launch' style='margin:8px 0 16px;'>
        <button id='open-developer' type='button' class='btn btn-secondary'
                title='PPA pricing &amp; equity returns (developer overlay)'
                disabled>
          View PPA pricing sensitivity (developer overlay)
        </button>
        <span id='developer-launch-note' class='note muted' style='margin-left:8px;'></span>
      </div>

      <h4>Capex breakdown (year 0)</h4>
      <p class='note'>Gross system cost less the SRES/STC rebates, which are
        netted off before financing. The <b>net year-0 total</b> is the capex
        carried into NPV, IRR and the developer overlay.</p>
      <div class='table-scroll'>
        <table class='summary' id='capex-breakdown-table'><thead></thead><tbody></tbody></table>
      </div>

      <h4>Cost component breakdown (year 1)</h4>
      <p class='note'>Baseline (no-system) vs with-system annual grid-import cost
        by component, and the resulting saving. <b>IRCR (reserve capacity) is a
        separate line from the Network (Western Power) tariff</b> — the battery
        reduces both. Note the IRCR saving is a steady-state annual figure that
        only takes effect from 1 October of the following hot season (see the
        IRCR timing note below).</p>
      <div class='table-scroll'>
        <table class='summary' id='cost-component-table'>
          <thead><tr><th>Component</th><th>Baseline</th><th>With system</th><th>Saving</th></tr></thead>
          <tbody></tbody>
        </table>
      </div>

      <h4>Annual cashflow model</h4>
      <p class='note' id='modal-xlsx-line'></p>
      <div class='table-scroll'>
        <table class='summary' id='modal-annual'><thead></thead><tbody></tbody></table>
      </div>

      <h4>IRCR (Reserve Capacity) calculation</h4>
      <p class='note'>
        Mode B window proxy: the customer's chargeable capacity is the
        median MW across the top-N highest-demand intervals inside the
        eligible Hot-Season weekday peak window. Annual cost = median MW ×
        TDL × Total × (1 + SRCC%) × RCP $/MW-year.
      </p>
      <p class='note'>
        <b>Timing:</b> IRCR is set by the demand measured during the hot season
        (Dec–Mar) and is billed over the Capacity Year that runs 1 October –
        30 September. So a BESS that shaves those hot-season peaks does not
        reduce the bill within that summer — the IRCR cost saving only takes
        effect from <b>1 October of the following hot season</b>, and the
        year-1 saving shown here is the steady-state annual figure.
      </p>
      <div id='ircr-breakdown'></div>

      <h4>Average daily load profile (year 1)</h4>
      <p class='note'>Mean kW by 30-minute slot of day. Compare baseline load against grid import after solar + BESS dispatch.</p>
      <div id='daily-chart' class='chart'></div>

      <h4>Load-duration curve (year 1)</h4>
      <p class='note'>kW sorted from highest to lowest across the year. The gap between the two curves is the demand reduction.</p>
      <div id='ldc-chart' class='chart'></div>

      <h4 id='monthly-heading'>30-minute interval data</h4>
      <p class='note' id='monthly-blurb'>
        Every 30-min interval in the selected month, plotted as a column chart.
        Pick a different month from the dropdown — the peak-demand month is loaded by default.
        <br>
        <b>Renewable exported/curtailed</b> (orange, below axis) is grid_export = max(0, solar + BESS discharge − load − BESS charge) — renewable energy not used on-site, whether exported to the grid or curtailed when export is capped. With the default rule-based dispatch the BESS never discharges past the load deficit, so this series is effectively solar-only-to-grid; the formula does permit BESS-to-grid if dispatch ever produces it (e.g. under an LP with a positive FiT).
      </p>
      <div class='month-controls'>
        <label for='month-select'>Month:</label>
        <select id='month-select'></select>
      </div>
      <div class='chart-wrap'>
        <div id='monthly-chart-baseline' class='chart'></div>
        <div class='chart-tooltip' id='monthly-tt-baseline'></div>
      </div>
      <div class='chart-wrap'>
        <div id='monthly-chart-with' class='chart'></div>
        <div class='chart-tooltip' id='monthly-tt-with'></div>
      </div>

      <h4 id='bess-heading'>BESS dispatch — charge, discharge &amp; SoC</h4>
      <p class='note'>
        Charge (positive) and discharge (negative) in kW each 30-min interval,
        plus the state of charge (kWh) line for the same month. Charge is sourced
        from on-site solar surplus by default (no grid-charging unless enabled);
        discharge fires when load &gt; solar in expensive-quartile intervals.
      </p>
      <div class='chart-wrap'>
        <div id='monthly-chart-bess' class='chart'></div>
        <div class='chart-tooltip' id='monthly-tt-bess'></div>
      </div>
      <div id='monthly-chart-bess-soc' class='chart'></div>
    </div>
  </div>
</div>

<div id='developer-modal' class='modal-overlay' hidden>
  <div class='modal'>
    <div class='modal-header'>
      <h3 id='developer-modal-title'>PPA pricing sensitivity (developer overlay)</h3>
      <button id='developer-modal-close' aria-label='Close' type='button'>&times;</button>
    </div>
    <div class='modal-body'>
      <p class='note' id='developer-modal-blurb'></p>
      <p class='note muted' id='developer-modal-bracket'></p>
      <div id='developer-modal-fees' style='margin:6px 0 14px;'></div>
      <details class='note' style='margin:6px 0 14px;'>
        <summary style='cursor:pointer; font-weight:600;'>What's the difference between this IRR and the stage-1 IRR?</summary>
        <p style='margin:6px 0 0;'>
          <b>Self-funded Project IRR</b> (stage 1, on the main outputs page) assumes the
          host customer pays the capex themselves and keeps every dollar of grid-cost
          savings. The system is treated as a customer asset; cashflows are
          ``savings − OPEX`` over the project life.
        </p>
        <p style='margin:6px 0 0;'>
          <b>Developer Project IRR</b> (this overlay, stage 2) assumes a third-party
          developer funds the capex, charges a $/kWh PPA on renewable energy supplied
          to the customer's load, takes a development fee + annual asset-management
          fee, and replaces the battery from a sinking fund. The IRR is post-fees,
          pre-debt, pre-tax — i.e. the unlevered return to the project entity.
          <b>Equity IRR</b> below is post-debt-service (50% LTC at 8% over 10y by default).
        </p>
        <p style='margin:6px 0 0;'>
          The two IRRs answer different questions: stage 1 = "is the box itself
          economic?", stage 2 = "given that it's economic, can a developer build it
          and earn an acceptable return while leaving the customer with savings?".
        </p>
      </details>
      <div class='table-scroll'>
        <table class='summary' id='developer-sens'><thead></thead><tbody></tbody></table>
      </div>
      <p class='note muted' id='developer-modal-notes' style='margin-top:10px;'></p>
    </div>
  </div>
</div>

<div id='developer-detail-modal' class='modal-overlay' hidden>
  <div class='modal'>
    <div class='modal-header'>
      <h3 id='developer-detail-title'>PPA price detail</h3>
      <button id='developer-detail-close' aria-label='Close' type='button'>&times;</button>
    </div>
    <div class='modal-body'>
      <div class='modal-kpis' id='developer-detail-kpis'></div>

      <h4>Annual PPA payments by customer</h4>
      <p class='note'>$/kWh × renewable energy supplied to load each year. Escalates at the configured PPA escalator (default 2.5% p.a.).</p>
      <div id='developer-ppa-chart' class='chart'></div>
      <div class='table-scroll'>
        <table class='summary' id='developer-ppa-table'><thead></thead><tbody></tbody></table>
      </div>

      <h4>Developer Project cashflow (post-fees, pre-debt)</h4>
      <p class='note'>Year-0 capex + dev fee, then per-year PPA revenue net of stage-1 OPEX, AMC, sinking-fund contribution and any replacement shortfall. This is the unlevered project return to the developer entity — distinct from the customer's stage-1 self-funded IRR on the main outputs page.</p>
      <div id='developer-investor-chart' class='chart'></div>
      <div class='table-scroll'>
        <table class='summary' id='developer-investor-table'><thead></thead><tbody></tbody></table>
      </div>

      <h4>Debt service (constant P+I, invariant across PPA prices)</h4>
      <p class='note'>Loan principal = 50% of capex (configurable), 8% all-in, level P+I over the tenor.</p>
      <div id='developer-debt-chart' class='chart'></div>
      <div class='table-scroll'>
        <table class='summary' id='developer-debt-table'><thead></thead><tbody></tbody></table>
      </div>

      <h4>Equity cashflow (post-fees, post-debt-service)</h4>
      <p class='note'>Investor project CF − debt service. Equity contribution year 0 = (capex − debt) + dev fee.</p>
      <div id='developer-equity-chart' class='chart'></div>
      <div class='table-scroll'>
        <table class='summary' id='developer-equity-table'><thead></thead><tbody></tbody></table>
      </div>

      <p class='note' id='developer-detail-xlsx-line' style='margin-top:14px;'></p>
    </div>
  </div>
</div>
"""


_MODAL_SCRIPT = """
<script>
(function () {
  const data = window.WEM_DRILLDOWN || {};
  const fmtMoney = function (v) {
    if (v === null || v === undefined || isNaN(v)) return '\\u2014';
    var sign = v < 0 ? '-' : '';
    var abs = Math.round(Math.abs(v)).toString().replace(/\\B(?=(\\d{3})+(?!\\d))/g, ',');
    return sign + '$' + abs;
  };
  const fmtNum = function (v, decimals) {
    if (v === null || v === undefined || isNaN(v)) return '\\u2014';
    return Number(v).toFixed(decimals == null ? 2 : decimals);
  };

  function buildKpis(cfg) {
    const c = data.configs[cfg];
    const irrTxt = (c.irr_pct == null) ? '\\u2014' : c.irr_pct.toFixed(1) + '%';
    const payTxt = (c.payback_years == null) ? 'no payback' : c.payback_years.toFixed(1) + ' yr';
    const npvTone = (c.npv_aud > 0) ? 'good' : 'bad';
    function kpi(label, value, sub, tone) {
      var t = tone ? (' ' + tone) : '';
      var subHtml = sub ? ('<div class="sub">' + sub + '</div>') : '';
      return '<div class="kpi' + t + '"><div class="label">' + label + '</div>'
           + '<div class="value">' + value + '</div>' + subHtml + '</div>';
    }
    return [
      kpi('Capex', fmtMoney(c.capex_aud), ''),
      kpi('NPV', fmtMoney(c.npv_aud), 'over ' + (c.annual.length) + ' yr', npvTone),
      kpi('IRR', irrTxt, 'Payback ' + payTxt),
      kpi('WP network tariff', c.tariff || '\\u2014', 'auto-selected'),
    ].join('');
  }

  function buildAnnualTable(cfg) {
    const c = data.configs[cfg];
    const cols = [
      ['year', 'Year', 0, ''],
      ['load_mwh', 'Load', 2, ' MWh'],
      ['grid_import_mwh', 'Grid import', 2, ' MWh'],
      ['renewable_supplied_mwh', 'Renewable supplied', 2, ' MWh'],
      ['solar_generation_mwh', 'Solar gen', 2, ' MWh'],
      ['solar_absorbed_mwh', 'Solar absorbed', 2, ' MWh'],
      ['absorption_pct', 'Absorption', 1, '%'],
      ['penetration_pct', 'Penetration', 1, '%'],
      ['ircr_mw', 'IRCR', 3, ' MW'],
      ['savings_aud', 'Savings', 0, ' $'],
      ['opex_aud', 'Opex', 0, ' $'],
      ['cashflow_aud', 'Net cashflow', 0, ' $'],
    ];
    var head = '<tr>' + cols.map(function (col) {
      return "<th data-col='" + col[0] + "' role='button' tabindex='0' title='click to sort'>"
           + col[1] + "<span class='sort-ind'></span></th>";
    }).join('') + '</tr>';
    var rows = c.annual.map(function (k) {
      return '<tr>' + cols.map(function (col) {
        var v = k[col[0]];
        var display;
        if (v === null || v === undefined || isNaN(v)) {
          display = (col[0] === 'absorption_pct') ? 'N/A' : '\\u2014';
        } else if (col[3] === ' $') {
          display = fmtMoney(v);
        } else {
          display = fmtNum(v, col[2]) + col[3];
        }
        var dv = (v === null || v === undefined) ? '' : v;
        return "<td data-value='" + dv + "'>" + display + '</td>';
      }).join('') + '</tr>';
    }).join('');
    return { head: head, body: rows };
  }

  function svgLineChart(series, opts) {
    // series: [{name, color, x, y}], opts: {title, xLabel, yLabel, width, height}
    opts = opts || {};
    var w = opts.width || 720, h = opts.height || 280;
    var ml = 60, mr = 14, mt = 12, mb = 38;
    var iw = w - ml - mr, ih = h - mt - mb;
    var allX = series.reduce(function (a, s) { return a.concat(s.x); }, []);
    var allY = series.reduce(function (a, s) { return a.concat(s.y); }, []);
    var xmin = Math.min.apply(null, allX), xmax = Math.max.apply(null, allX);
    var ymin = 0, ymax = Math.max.apply(null, allY);
    if (xmax === xmin) xmax = xmin + 1;
    if (ymax === ymin) ymax = ymin + 1;
    function sx(v) { return ml + (v - xmin) / (xmax - xmin) * iw; }
    function sy(v) { return mt + ih - (v - ymin) / (ymax - ymin) * ih; }

    var grid = '';
    for (var i = 0; i <= 4; i++) {
      var y = mt + ih * i / 4;
      var val = ymax - (ymax - ymin) * i / 4;
      grid += "<line x1='" + ml + "' y1='" + y + "' x2='" + (ml + iw) + "' y2='" + y
            + "' stroke='#e2e8f0' stroke-width='1'/>"
            + "<text x='" + (ml - 8) + "' y='" + (y + 3) + "' text-anchor='end' "
            + "font-size='10' fill='#64748b'>" + Math.round(val).toLocaleString() + "</text>";
    }
    for (var j = 0; j <= 5; j++) {
      var x = ml + iw * j / 5;
      var xv = xmin + (xmax - xmin) * j / 5;
      grid += "<line x1='" + x + "' y1='" + mt + "' x2='" + x + "' y2='" + (mt + ih)
            + "' stroke='#f1f5f9' stroke-width='1'/>"
            + "<text x='" + x + "' y='" + (h - 10) + "' text-anchor='middle' "
            + "font-size='10' fill='#64748b'>"
            + (opts.xFormatter ? opts.xFormatter(xv) : xv.toFixed(1)) + "</text>";
    }

    var paths = series.map(function (s) {
      var d = s.x.map(function (xv, i) {
        return (i === 0 ? 'M' : 'L') + sx(xv).toFixed(1) + ' ' + sy(s.y[i]).toFixed(1);
      }).join(' ');
      return "<path d='" + d + "' fill='none' stroke='" + s.color
           + "' stroke-width='2' stroke-linejoin='round'/>";
    }).join('');

    var legend = "<g transform='translate(" + (ml + 8) + ',' + (mt + 4) + ")'>"
               + series.map(function (s, i) {
                   return "<g transform='translate(0," + (i * 18) + ")'>"
                        + "<rect width='14' height='3' y='6' fill='" + s.color + "'/>"
                        + "<text x='20' y='10' font-size='11' fill='#0f172a'>" + s.name + "</text></g>";
                 }).join('') + "</g>";

    var titleEl = opts.title
      ? "<text x='" + (ml + iw / 2) + "' y='" + (mt - 2) + "' text-anchor='middle' "
        + "font-size='11' fill='#1e3a8a' font-weight='600'>" + opts.title + "</text>"
      : '';
    var yLabelEl = opts.yLabel
      ? "<text x='" + (ml - 44) + "' y='" + (mt + ih / 2) + "' transform='rotate(-90 "
        + (ml - 44) + ',' + (mt + ih / 2) + ")' text-anchor='middle' font-size='11' "
        + "fill='#64748b'>" + opts.yLabel + "</text>"
      : '';

    return "<svg viewBox='0 0 " + w + ' ' + h + "' xmlns='http://www.w3.org/2000/svg' "
         + "preserveAspectRatio='xMidYMid meet' style='width:100%;height:auto;'>"
         + grid + paths + legend + titleEl + yLabelEl + "</svg>";
  }

  function drawDailyChart(cfg) {
    var c = data.configs[cfg];
    var x = Array.from({length: 48}, function (_, i) { return i * 0.5; });
    var baseline = data.original_load_daily_kw || [];
    var withSys = c.daily_with_renewables_kw || [];
    if (!baseline.length && !withSys.length) {
      document.getElementById('daily-chart').innerHTML =
        '<p class="note">No daily-profile data available.</p>';
      return;
    }
    var svg = svgLineChart([
      {name: 'Load (no system)', color: '#94a3b8', x: x, y: baseline},
      {name: 'Grid import (with system)', color: '#1e3a8a', x: x, y: withSys},
    ], {
      title: 'Average daily profile (kW)',
      yLabel: 'kW',
      xFormatter: function (v) {
        var h = Math.floor(v); var m = Math.round((v - h) * 60);
        return (h < 10 ? '0' : '') + h + ':' + (m < 10 ? '0' : '') + m;
      },
    });
    document.getElementById('daily-chart').innerHTML = svg;
  }

  // Series shape: [{kw: [...], color: '#xxx', name: 'Load'}, ...]
  // Negative-side series have `negative: true`.
  // Tooltip series (per-interval rows in the tooltip) come from `legend`.
  function svgStackedBarChart(seriesPos, seriesNeg, opts) {
    opts = opts || {};
    var w = opts.width || 1100, h = opts.height || 280;
    var ml = 60, mr = 14, mt = 32, mb = 50;
    var iw = w - ml - mr, ih = h - mt - mb;
    var n = 0;
    for (var i = 0; i < seriesPos.length; i++) n = Math.max(n, seriesPos[i].kw.length);
    for (var j = 0; j < seriesNeg.length; j++) n = Math.max(n, seriesNeg[j].kw.length);
    if (!n) return '<p class="note">No data for this month.</p>';

    // Compute combined positive/negative extremes across all bars.
    var posMax = 0, negMax = 0;
    for (var t = 0; t < n; t++) {
      var pSum = 0;
      for (var pi = 0; pi < seriesPos.length; pi++) pSum += (seriesPos[pi].kw[t] || 0);
      if (pSum > posMax) posMax = pSum;
      for (var ni = 0; ni < seriesNeg.length; ni++) {
        var v = seriesNeg[ni].kw[t] || 0;
        if (v > negMax) negMax = v;
      }
    }
    var refMax = Math.max(posMax, opts.yMaxRef || 0);
    refMax = Math.ceil((refMax || 10) / 10) * 10;
    negMax = Math.ceil((negMax || 0) / 10) * 10;
    var total = refMax + negMax;
    if (total <= 0) total = 10;
    var zeroY = mt + (refMax / total) * ih;
    var bw = iw / n;

    function yPos(kw) { return zeroY - (kw / total) * ih; }

    // Gridlines (positive at quarters, negative at midline if present).
    var grid = '';
    for (var g = 0; g <= 4; g++) {
      var val = refMax - refMax * g / 4;
      var ly = mt + ih * g / 4 * (refMax / total);
      grid += "<line x1='" + ml + "' y1='" + ly + "' x2='" + (ml + iw) + "' y2='" + ly
            + "' stroke='#e2e8f0' stroke-width='1'/>"
            + "<text x='" + (ml - 8) + "' y='" + (ly + 3) + "' text-anchor='end' "
            + "font-size='10' fill='#64748b'>" + Math.round(val).toLocaleString() + "</text>";
    }
    if (negMax > 0) {
      var lyN = zeroY + (negMax / total) * ih;
      grid += "<line x1='" + ml + "' y1='" + lyN + "' x2='" + (ml + iw) + "' y2='" + lyN
            + "' stroke='#e2e8f0' stroke-width='1'/>"
            + "<text x='" + (ml - 8) + "' y='" + (lyN + 3) + "' text-anchor='end' "
            + "font-size='10' fill='#64748b'>" + (-Math.round(negMax)).toLocaleString() + "</text>";
      // Bold zero line.
      grid += "<line x1='" + ml + "' y1='" + zeroY + "' x2='" + (ml + iw) + "' y2='" + zeroY
            + "' stroke='#94a3b8' stroke-width='1.4'/>";
    }

    // Draw stacked positive bars.
    var bars = '';
    for (var k = 0; k < n; k++) {
      var x = ml + k * bw;
      var stackTop = zeroY;
      for (var pj = 0; pj < seriesPos.length; pj++) {
        var v = seriesPos[pj].kw[k] || 0;
        if (v <= 0) continue;
        var barTop = stackTop - (v / total) * ih;
        bars += "<rect x='" + x.toFixed(2) + "' y='" + barTop.toFixed(2)
              + "' width='" + bw.toFixed(2) + "' height='" + ((v / total) * ih).toFixed(2)
              + "' fill='" + seriesPos[pj].color + "' fill-opacity='0.9'/>";
        stackTop = barTop;
      }
      for (var nj = 0; nj < seriesNeg.length; nj++) {
        var vn = seriesNeg[nj].kw[k] || 0;
        if (vn <= 0) continue;
        var hb = (vn / total) * ih;
        bars += "<rect x='" + x.toFixed(2) + "' y='" + zeroY.toFixed(2)
              + "' width='" + bw.toFixed(2) + "' height='" + hb.toFixed(2)
              + "' fill='" + seriesNeg[nj].color + "' fill-opacity='0.85'/>";
      }
    }

    // X axis date+time labels (one per day).
    var step = Math.max(1, Math.round(n / 12));
    var xticks = '';
    for (var tt = 0; tt < n; tt += step) {
      var lx = ml + (tt + 0.5) * bw;
      var lab = opts.xLabels && opts.xLabels[tt] ? opts.xLabels[tt] : '';
      if (!lab) continue;
      xticks += "<line x1='" + lx + "' y1='" + (mt + ih) + "' x2='" + lx + "' y2='"
              + (mt + ih + 4) + "' stroke='#94a3b8'/>"
              + "<text x='" + lx + "' y='" + (h - 22) + "' text-anchor='middle' "
              + "font-size='9' fill='#64748b'>" + lab[0] + "</text>"
              + "<text x='" + lx + "' y='" + (h - 12) + "' text-anchor='middle' "
              + "font-size='9' fill='#94a3b8'>" + lab[1] + "</text>";
    }

    var titleEl = opts.title
      ? "<text x='" + (ml + iw / 2) + "' y='" + (mt - 18) + "' text-anchor='middle' "
        + "font-size='12' fill='#1e3a8a' font-weight='600'>" + opts.title + "</text>"
      : '';
    // Legend along the top right of the chart area.
    var legend = '';
    var legendX = ml + 6, legendY = mt - 6;
    var allSeries = seriesPos.concat(seriesNeg);
    for (var li = 0; li < allSeries.length; li++) {
      legend += "<rect x='" + legendX + "' y='" + (legendY - 8) + "' width='11' "
              + "height='8' fill='" + allSeries[li].color + "' fill-opacity='0.9'/>"
              + "<text x='" + (legendX + 16) + "' y='" + (legendY - 1) + "' "
              + "font-size='10' fill='#0f172a'>" + allSeries[li].name + "</text>";
      legendX += 18 + allSeries[li].name.length * 6.4;
    }

    var yLabelEl = "<text x='" + 14 + "' y='" + (mt + ih / 2) + "' transform='rotate(-90 "
      + 14 + ',' + (mt + ih / 2) + ")' text-anchor='middle' font-size='11' "
      + "fill='#64748b'>kW</text>";

    return ("<svg viewBox='0 0 " + w + ' ' + h + "' xmlns='http://www.w3.org/2000/svg' "
         + "preserveAspectRatio='xMidYMid meet' "
         + "data-ml='" + ml + "' data-iw='" + iw + "' data-bw='" + bw + "' data-n='" + n + "' "
         + "style='width:100%;height:auto;display:block;'>"
         + titleEl + grid + bars + xticks + legend + yLabelEl + "</svg>");
  }

  function buildXLabels(startIso, n) {
    // Returns an array of length n; entries are either '' or [date, time].
    // We only populate the start-of-day markers (every 48 intervals).
    var labels = new Array(n);
    if (!startIso) return labels;
    var start = new Date(startIso);
    for (var i = 0; i < n; i++) {
      if (i === 0 || i % 48 === 0) {
        var t = new Date(start.getTime() + i * 30 * 60 * 1000);
        var mm = String(t.getMonth() + 1).padStart(2, '0');
        var dd = String(t.getDate()).padStart(2, '0');
        var HH = String(t.getHours()).padStart(2, '0');
        var MM = String(t.getMinutes()).padStart(2, '0');
        labels[i] = [mm + '-' + dd, HH + ':' + MM];
      } else {
        labels[i] = '';
      }
    }
    return labels;
  }

  // Day-of-week + time label for tooltip use.
  function tooltipDateLabel(startIso, i) {
    if (!startIso) return '';
    var t = new Date(new Date(startIso).getTime() + i * 30 * 60 * 1000);
    var days = ['Sun', 'Mon', 'Tue', 'Wed', 'Thu', 'Fri', 'Sat'];
    var dd = String(t.getDate()).padStart(2, '0');
    var months = ['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'];
    var HH = String(t.getHours()).padStart(2, '0');
    var MM = String(t.getMinutes()).padStart(2, '0');
    return days[t.getDay()] + ', ' + dd + ' ' + months[t.getMonth()] + ' '
         + t.getFullYear() + ' · ' + HH + ':' + MM;
  }

  function renderTooltip(legendItems, startIso, i) {
    var label = tooltipDateLabel(startIso, i);
    var rows = legendItems.map(function (item) {
      var v = item.kw[i];
      var disp;
      if (v === null || v === undefined || isNaN(v)) {
        disp = '\\u2014';
      } else if (item.negative) {
        disp = '-' + Number(v).toFixed(1) + ' kW';
      } else {
        disp = Number(v).toFixed(1) + ' kW';
      }
      return "<div class='tt-row'>"
           + "<span><span class='swatch' style='background:" + item.color + "'></span>"
           + item.name + "</span>"
           + "<span class='tt-value'>" + disp + "</span></div>";
    }).join('');
    return "<div class='tt-date'>" + label + "</div>" + rows;
  }

  function attachTooltip(chartDiv, tooltipDiv, seriesItems, startIso) {
    var svg = chartDiv.querySelector('svg');
    if (!svg) return;
    var ml = parseFloat(svg.getAttribute('data-ml'));
    var iw = parseFloat(svg.getAttribute('data-iw'));
    var bw = parseFloat(svg.getAttribute('data-bw'));
    var n = parseInt(svg.getAttribute('data-n'), 10);
    svg.addEventListener('mousemove', function (ev) {
      var rect = svg.getBoundingClientRect();
      // Map clientX into SVG user coordinates (viewBox width 1100).
      var vb = svg.viewBox.baseVal.width;
      var xUser = (ev.clientX - rect.left) * (vb / rect.width);
      var idx = Math.floor((xUser - ml) / bw);
      if (idx < 0 || idx >= n) {
        tooltipDiv.classList.remove('visible');
        return;
      }
      tooltipDiv.innerHTML = renderTooltip(seriesItems, startIso, idx);
      tooltipDiv.classList.add('visible');
      // Position above the cursor inside the chart wrap.
      var wrapRect = tooltipDiv.parentElement.getBoundingClientRect();
      tooltipDiv.style.left = (ev.clientX - wrapRect.left) + 'px';
      tooltipDiv.style.top = (ev.clientY - wrapRect.top - 12) + 'px';
    });
    svg.addEventListener('mouseleave', function () {
      tooltipDiv.classList.remove('visible');
    });
  }

  function drawMonthlyBars(cfg, monthKey) {
    var c = data.configs[cfg] || {};
    var monthData = (data.load_monthly_by_month || {})[monthKey] || {};
    var loadKw = monthData.kw || [];
    var gridKw = (c.monthly_grid_kw_by_month || {})[monthKey] || [];
    var exportKw = (c.monthly_export_kw_by_month || {})[monthKey] || [];
    var startIso = monthData.start_iso || '';
    var n = Math.max(loadKw.length, gridKw.length);
    var heading = document.getElementById('monthly-heading');
    if (monthKey) heading.textContent = '30-minute interval data — ' + monthKey;

    var baselineDiv = document.getElementById('monthly-chart-baseline');
    var withDiv = document.getElementById('monthly-chart-with');
    var ttBase = document.getElementById('monthly-tt-baseline');
    var ttWith = document.getElementById('monthly-tt-with');

    if (!n) {
      baselineDiv.innerHTML = '<p class="note">No interval data for this month.</p>';
      withDiv.innerHTML = '';
      return;
    }

    // Renewable energy consumed onsite = baseline load − grid import (floored at 0).
    var renewableConsumedKw = new Array(n);
    for (var i = 0; i < n; i++) {
      renewableConsumedKw[i] = Math.max(0, (loadKw[i] || 0) - (gridKw[i] || 0));
    }

    var xLabels = buildXLabels(startIso, n);
    // Shared y-axis reference: max(baseline_kw, grid+renew stack).
    var refMax = 0;
    for (var j = 0; j < n; j++) {
      var stack = (gridKw[j] || 0) + renewableConsumedKw[j];
      if (loadKw[j] > refMax) refMax = loadKw[j];
      if (stack > refMax) refMax = stack;
    }

    // Baseline (single grey series).
    var baselineSeries = [{name: 'Load', kw: loadKw, color: '#94a3b8'}];
    baselineDiv.innerHTML = svgStackedBarChart(baselineSeries, [], {
      title: 'Baseline load — no renewables',
      xLabels: xLabels,
      yMaxRef: refMax,
    });
    attachTooltip(baselineDiv, ttBase, baselineSeries, startIso);

    // With-system: grid import (blue) + renewable consumed (green) stacked,
    // export to grid drawn below the zero line (orange/red).
    var withPos = [
      {name: 'Grid import', kw: gridKw, color: '#1e3a8a'},
      {name: 'Renewable consumed onsite', kw: renewableConsumedKw, color: '#16a34a'},
    ];
    var withNeg = [
      {name: 'Renewable exported/curtailed', kw: exportKw, color: '#f97316', negative: true},
    ];
    withDiv.innerHTML = svgStackedBarChart(withPos, withNeg, {
      title: 'With solar + BESS — stacked, export below zero',
      xLabels: xLabels,
      yMaxRef: refMax,
    });
    attachTooltip(withDiv, ttWith, withPos.concat(withNeg), startIso);

    drawBessMonthly(cfg, monthKey, xLabels, startIso);
  }

  function drawBessMonthly(cfg, monthKey, xLabels, startIso) {
    var c = data.configs[cfg] || {};
    var chargeKw = (c.monthly_bess_charge_kw_by_month || {})[monthKey] || [];
    var dischargeKw = (c.monthly_bess_discharge_kw_by_month || {})[monthKey] || [];
    var socKwh = (c.monthly_bess_soc_kwh_by_month || {})[monthKey] || [];
    var bessDiv = document.getElementById('monthly-chart-bess');
    var bessTt = document.getElementById('monthly-tt-bess');
    var socDiv = document.getElementById('monthly-chart-bess-soc');
    var n = Math.max(chargeKw.length, dischargeKw.length, socKwh.length);
    if (!n) {
      bessDiv.innerHTML = '<p class="note">No BESS data for this month (no battery in this config, or no dispatch).</p>';
      socDiv.innerHTML = '';
      return;
    }
    // Charge above zero, discharge below zero.
    var posSeries = [{name: 'BESS charge', kw: chargeKw, color: '#0d9488'}];
    var negSeries = [{name: 'BESS discharge', kw: dischargeKw, color: '#f59e0b', negative: true}];
    bessDiv.innerHTML = svgStackedBarChart(posSeries, negSeries, {
      title: 'BESS charge (above zero) / discharge (below zero) — kW per 30-min',
      xLabels: xLabels,
    });
    attachTooltip(bessDiv, bessTt, posSeries.concat(negSeries), startIso);
    // SoC line chart underneath — full month at 30-min cadence.
    var socX = [];
    var socY = [];
    for (var i = 0; i < socKwh.length; i++) {
      socX.push(i);
      socY.push(socKwh[i]);
    }
    socDiv.innerHTML = svgLineChart(
      [{name: 'SoC (kWh)', color: '#1e3a8a', x: socX, y: socY}],
      {
        title: 'BESS state of charge — kWh',
        xLabel: '30-min interval (' + startIso.slice(0, 7) + ')',
        yLabel: 'kWh',
        height: 200,
      },
    );
  }

  function populateMonthSelect(cfg) {
    var sel = document.getElementById('month-select');
    if (!sel) return;
    sel.innerHTML = '';
    var months = data.available_months || [];
    months.forEach(function (mk) {
      var opt = document.createElement('option');
      opt.value = mk;
      opt.textContent = mk;
      sel.appendChild(opt);
    });
    var defaultMonth = data.peak_month_key || (months.length ? months[0] : '');
    if (defaultMonth) sel.value = defaultMonth;
    sel.onchange = function () { drawMonthlyBars(cfg, sel.value); };
    return defaultMonth;
  }

  function drawLdc(cfg) {
    var c = data.configs[cfg];
    var x = data.original_load_ldc_pct || [];
    var baseline = data.original_load_ldc_kw || [];
    var withX = c.ldc_with_renewables_pct || [];
    var withY = c.ldc_with_renewables_kw || [];
    if (!baseline.length && !withY.length) {
      document.getElementById('ldc-chart').innerHTML =
        '<p class="note">No LDC data available.</p>';
      return;
    }
    var svg = svgLineChart([
      {name: 'Load (no system)', color: '#94a3b8', x: x, y: baseline},
      {name: 'Grid import (with system)', color: '#1e3a8a', x: withX, y: withY},
    ], {
      title: 'Load-duration curve (kW)',
      yLabel: 'kW',
      xFormatter: function (v) { return v.toFixed(0) + '%'; },
    });
    document.getElementById('ldc-chart').innerHTML = svg;
  }

  function fmtPerKwh(v) {
    if (v === null || v === undefined || isNaN(v)) return '\\u2014';
    return '$' + Number(v).toFixed(4);
  }

  var COMPONENT_LABELS = [
    ['energy', 'Energy'],
    ['renewable_product', 'Greenpower'],
    ['network', 'Network'],
    ['lgc', 'Mandatory LGC'],
    ['stc', 'Mandatory STC'],
    ['ircr', 'Reserve capacity'],
    ['ess', 'AEMO essential system services (ancillary services)'],
    ['market_fees', 'Market fees'],
    ['losses_uplift', 'Losses uplift (informational)'],
    ['export_revenue', 'Export revenue (\\u2212)'],
    ['total', 'TOTAL'],
  ];

  function openCostModal(cfgId) {
    var c = data.configs[cfgId];
    if (!c) return;
    document.getElementById('cost-modal-title').textContent =
      'Cost breakdown: ' + c.label;
    var loadKwh = data.annual_load_kwh || 0;
    var gridKwh = c.year1_grid_import_kwh || 0;
    document.getElementById('cost-modal-blurb').innerHTML =
      'Annual load: <b>' + (loadKwh / 1000).toFixed(1) + ' MWh</b> ' +
      '\\u00b7 Grid import: <b>' + (gridKwh / 1000).toFixed(1) + ' MWh</b> ' +
      '\\u00b7 Tariff: <b>' + (c.tariff || '\\u2014') + '</b>';

    var baseline = c.baseline_breakdown_aud || {};
    var withSys = c.with_system_breakdown_aud || {};
    var bodyRows = COMPONENT_LABELS.map(function (pair) {
      var key = pair[0], label = pair[1];
      var b = baseline[key];
      var w = withSys[key];
      var savings = (b !== undefined && w !== undefined) ? (b - w) : null;
      var perKwhB = (loadKwh > 0 && b !== undefined) ? b / loadKwh : null;
      var perKwhW = (gridKwh > 0 && w !== undefined) ? w / gridKwh : null;
      var rowClass = (key === 'total') ? " style='font-weight:600;background:#eff6ff;'" : '';
      return '<tr' + rowClass + '>'
           + '<td>' + label + '</td>'
           + '<td>' + fmtMoney(b) + '</td>'
           + '<td>' + fmtMoney(w) + '</td>'
           + '<td>' + fmtMoney(savings) + '</td>'
           + '<td>' + fmtPerKwh(perKwhB) + '</td>'
           + '<td>' + fmtPerKwh(perKwhW) + '</td>'
           + '</tr>';
    }).join('');
    document.getElementById('cost-breakdown-table').tBodies[0].innerHTML = bodyRows;

    // Tariff alternatives — annual $ + $/kWh of load.
    var alts = data.tariff_alternatives || [];
    var altRows = alts.map(function (t) {
      var pricedYes = t.annual_aud !== null && t.annual_aud !== undefined;
      var perKwh = pricedYes && loadKwh > 0 ? t.annual_aud / loadKwh : null;
      var pill = t.eligible
        ? "<span class='eligible-yes'>Eligible</span>"
        : "<span class='eligible-no'>Excluded</span>";
      var marker = (t.code === c.tariff) ? " &laquo; chosen" : '';
      return '<tr>'
           + '<td><b>' + t.code + '</b>' + marker + '</td>'
           + '<td>' + pill + '</td>'
           + '<td>' + (t.reason || '') + '</td>'
           + '<td>' + (pricedYes ? fmtMoney(t.annual_aud) : '\\u2014') + '</td>'
           + '<td>' + (perKwh !== null ? fmtPerKwh(perKwh) : '\\u2014') + '</td>'
           + '</tr>';
    }).join('');
    document.getElementById('tariff-alts-table').tBodies[0].innerHTML = altRows;

    var flags = data.tariff_selection_flags || {include_rt5_rt6: true, exclude_demand_tariffs: false};
    var bits = [];
    bits.push(
      flags.include_rt5_rt6
        ? '<b>RT5/RT6 metered demand tariffs included</b> in the auto-selection envelope.'
        : '<b>RT5/RT6 metered demand tariffs excluded</b> from the auto-selection envelope '
          + '(user opted out — typical when load is forecast/synthetic).'
    );
    if (flags.exclude_demand_tariffs) {
      bits.push('All demand-billed tariffs excluded by request.');
    }
    document.getElementById('tariff-alts-flags').innerHTML = bits.join(' ');

    document.getElementById('cost-modal').hidden = false;
  }

  function closeCostModal() {
    document.getElementById('cost-modal').hidden = true;
  }

  function buildIrcrBreakdown(cfg) {
    var c = data.configs[cfg];
    var b = c && c.ircr_breakdown;
    if (!b || !b.by_cap_year || !b.by_cap_year.length) {
      return "<p class='note muted'>No IRCR breakdown available for this scenario.</p>";
    }
    return b.by_cap_year.map(function (cy) {
      var rateRows =
        "<tr><td>Median MW (across top " + cy.n_intervals + " intervals)</td>"
          + "<td>" + fmtNum(cy.median_mw, 4) + " MW</td></tr>"
        + "<tr><td>TDL (transmission distribution loss)</td>"
          + "<td>" + fmtNum(cy.tdl, 4) + "</td></tr>"
        + "<tr><td>Total ratio</td>"
          + "<td>" + fmtNum(cy.total, 4) + "</td></tr>"
        + "<tr><td>SRCC</td>"
          + "<td>" + fmtNum(cy.srcc_pct, 2) + "%</td></tr>"
        + "<tr><td>Reserve Capacity Price</td>"
          + "<td>" + fmtMoney(cy.rcp_per_mw_year) + " / MW / yr</td></tr>"
        + "<tr><td><b>Capacity-adjusted MW</b></td>"
          + "<td><b>" + fmtNum(cy.capacity_mw, 4) + " MW</b></td></tr>"
        + "<tr><td><b>Annual IRCR cost</b></td>"
          + "<td><b>" + fmtMoney(cy.annual_cost_aud) + "</b></td></tr>";
      var intervalRows = (cy.intervals || []).map(function (iv, i) {
        return '<tr>'
             + '<td>' + (i + 1) + '</td>'
             + '<td>' + iv.ts + '</td>'
             + '<td>' + fmtNum(iv.kwh, 2) + '</td>'
             + '<td>' + fmtNum(iv.mw, 4) + '</td>'
             + '</tr>';
      }).join('');
      return ""
        + "<h5 style='margin:14px 0 4px;'>Capacity year ending " + cy.cap_year
        + " &nbsp;<span class='muted' style='font-weight:normal;'>(window " + (cy.window || '17:00-19:00')
        + ", Hot Season weekdays)</span></h5>"
        + "<div class='table-scroll'><table class='summary'>"
        + "<thead><tr><th>Parameter</th><th>Value</th></tr></thead>"
        + "<tbody>" + rateRows + "</tbody></table></div>"
        + "<p class='note' style='margin-top:8px;'>Intervals used to compute the median "
        + "(sorted highest demand first):</p>"
        + "<div class='table-scroll'><table class='summary'>"
        + "<thead><tr><th>#</th><th>Interval (30-min ending)</th>"
        + "<th>Grid import (kWh)</th><th>Demand (MW)</th></tr></thead>"
        + "<tbody>" + intervalRows + "</tbody></table></div>";
    }).join('');
  }

  function buildCapexBreakdown(cfg) {
    var c = data.configs[cfg];
    var b = (c && c.capex_breakdown) || {};
    var rows = [
      ['Solar', b.capex_solar],
      ['BESS (all-in $/kWh)', b.capex_bess_energy],
      ['Balance of system', b.capex_bos],
      ['Solar SRES rebate', b.discount_solar],
      ['BESS STC rebate', b.discount_bess],
    ];
    var head = '<tr><th>Component</th><th style="text-align:right;">AUD</th></tr>';
    var body = '';
    rows.forEach(function (r) {
      if (r[1] == null) return;
      var val = Number(r[1]);
      // Rebates are stored negative — show them green so it is obvious they
      // net OFF the gross capex.
      var style = 'text-align:right;' + (val < 0 ? 'color:#059669;' : '');
      body += '<tr><td>' + r[0] + '</td><td style="' + style + '">'
        + fmtMoney(val) + '</td></tr>';
    });
    var total = (b.year0_total != null) ? Number(b.year0_total) : Number(c.capex_aud);
    body += '<tr style="font-weight:700;border-top:2px solid #cbd5e1;">'
      + '<td>Net year-0 capex (after rebates)</td>'
      + '<td style="text-align:right;">' + fmtMoney(total) + '</td></tr>';
    return {head: head, body: body};
  }

  function buildCostComponentBreakdown(cfg) {
    var c = data.configs[cfg];
    var baseline = c.baseline_breakdown_aud || {};
    var withSys = c.with_system_breakdown_aud || {};
    return COMPONENT_LABELS.map(function (pair) {
      var key = pair[0], label = pair[1];
      var b = baseline[key], w = withSys[key];
      if (b === undefined && w === undefined) return '';
      var saving = (b !== undefined && w !== undefined) ? (b - w) : null;
      var cls = (key === 'total') ? " style='font-weight:700;background:#eff6ff;'" : '';
      return '<tr' + cls + '><td>' + label + '</td>'
        + '<td style="text-align:right;">' + fmtMoney(b) + '</td>'
        + '<td style="text-align:right;">' + fmtMoney(w) + '</td>'
        + '<td style="text-align:right;">' + fmtMoney(saving) + '</td></tr>';
    }).join('');
  }

  function openModal(cfg) {
    var c = data.configs[cfg];
    if (!c) return;
    document.getElementById('modal-title').textContent = 'Cashflow drill-down: ' + c.label;
    document.getElementById('modal-kpis').innerHTML = buildKpis(cfg);
    var cb = buildCapexBreakdown(cfg);
    var cbTbl = document.getElementById('capex-breakdown-table');
    cbTbl.tHead.innerHTML = cb.head;
    cbTbl.tBodies[0].innerHTML = cb.body;
    document.getElementById('cost-component-table').tBodies[0].innerHTML =
      buildCostComponentBreakdown(cfg);
    var t = buildAnnualTable(cfg);
    var tbl = document.getElementById('modal-annual');
    tbl.tHead.innerHTML = t.head;
    tbl.tBodies[0].innerHTML = t.body;
    // Initialise sorting on the modal table too.
    if (window.WEM_INIT_SORT) window.WEM_INIT_SORT(tbl);
    document.getElementById('ircr-breakdown').innerHTML = buildIrcrBreakdown(cfg);
    drawDailyChart(cfg);
    drawLdc(cfg);
    var defaultMonth = populateMonthSelect(cfg);
    drawMonthlyBars(cfg, defaultMonth);
    var xlsxLine = document.getElementById('modal-xlsx-line');
    if (c.xlsx_path) {
      xlsxLine.innerHTML = 'Download the full cashflow model as Excel: '
        + "<a href='" + c.xlsx_path + "' download>" + c.xlsx_path + '</a>';
    } else {
      xlsxLine.innerHTML = '<span class="muted">No XLSX export available for this config.</span>';
    }
    // Stage-2 developer overlay button — enabled iff a feasible analysis exists.
    var devBtn = document.getElementById('open-developer');
    var devNote = document.getElementById('developer-launch-note');
    if (c.developer && c.developer.feasible) {
      devBtn.disabled = false;
      devBtn.setAttribute('data-config', cfg);
      devNote.textContent = '';
    } else if (c.developer && !c.developer.feasible) {
      devBtn.disabled = true;
      devBtn.removeAttribute('data-config');
      devNote.textContent = (c.developer.notes || []).join(' ') || 'No feasible PPA band for this config.';
    } else {
      devBtn.disabled = true;
      devBtn.removeAttribute('data-config');
      devNote.textContent = 'Developer overlay not computed (stage-1 NPV is non-positive or developer config disabled).';
    }
    document.getElementById('cfg-modal').hidden = false;
  }

  function closeModal() {
    document.getElementById('cfg-modal').hidden = true;
  }

  // ------------- Developer overlay (stage-2) modals --------------

  function openDevModal(cfgId) {
    var c = data.configs[cfgId];
    if (!c || !c.developer || !c.developer.feasible) return;
    var d = c.developer;
    var pp0 = d.price_points[0] || {};
    document.getElementById('developer-modal-title').textContent =
      'PPA pricing sensitivity: ' + c.label;
    document.getElementById('developer-modal-blurb').innerHTML =
      '$/kWh PPA prices between the equity-IRR floor and the customer-savings cap. '
      + '<b style="color:#1e3a8a;">Click any row (or its &ldquo;View cashflows&rdquo; button) '
      + 'to see the underlying investor, debt and equity cashflows.</b>';
    document.getElementById('developer-modal-bracket').innerHTML =
      'Bracket: ppa_min (incl. rooftop rental) = <b>' + fmtMoneyKwh(d.ppa_min_per_kwh) + '</b>'
      + (d.ppa_min_per_kwh_no_rent != null
          ? ' &nbsp;·&nbsp; ppa_min (excl. rental) = <b>' + fmtMoneyKwh(d.ppa_min_per_kwh_no_rent) + '</b>'
          : '')
      + ' &nbsp;·&nbsp; ppa_max = <b>' + fmtMoneyKwh(d.ppa_max_per_kwh) + '</b>'
      + ' &nbsp;·&nbsp; ' + (d.price_points.length) + ' price points'
      + (d.replacement_years.length
          ? ' &nbsp;·&nbsp; battery replacement years: ' + d.replacement_years.join(', ')
          : '');

    // Fee + capital structure KPIs (invariant across PPA prices, so they
    // belong here at the top of the overlay rather than inside each
    // price-point detail).
    function kpi(label, value, sub) {
      var subHtml = sub ? ('<div class="sub">' + sub + '</div>') : '';
      return '<div class="kpi"><div class="label">' + label + '</div>'
           + '<div class="value">' + value + '</div>' + subHtml + '</div>';
    }
    document.getElementById('developer-modal-fees').innerHTML =
      '<div class="kpi-grid">'
      + kpi('Capex', fmtMoney(c.capex_aud), 'year-0 system cost')
      + kpi('Development Mgt fee',
            fmtMoney(pp0.dev_fee_aud),
            (pp0.dev_fee_pct_of_capex || 0).toFixed(2) + '% of capex, year 0')
      + kpi('Asset Mgt fee (Y1)',
            fmtMoney(pp0.amc_year1_aud),
            (pp0.amc_pct_of_capex_per_year || 0).toFixed(2) + '% p.a. of capex, CPI-escalated')
      + kpi('Debt', fmtMoney(pp0.debt_aud), 'LVR ' + (pp0.lvr_pct || 0).toFixed(1) + '%')
      + kpi('Equity', fmtMoney(pp0.equity_aud), 'capex − debt + dev fee')
      + kpi('Rooftop rental (Y1)',
            fmtMoney(d.rooftop_rent_year1_aud || 0),
            (d.rooftop_absorption_pct || 0).toFixed(1) + '% absorption → $'
            + (d.rooftop_rent_rate_per_kwp || 0).toFixed(2) + '/kWp/yr, CPI-escalated')
      + '</div>';

    var headers = [
      ['PPA $/kWh', 4], ['Equity IRR', 1], ['Y1 equity yield', 1],
      ['Avg-life equity yield', 1], ['Developer Project IRR', 1],
      ['Y1 customer savings', 'm'], ['% reduction total elec', 1],
      ['Y1 GreenPower', 'm'], ['Y1 PPA paid by customer', 'm'],
      ['Y1 rooftop rental', 'm'],
      ['Debt $', 'm'], ['Equity $', 'm'], ['LVR %', 1],
      ['', 'detail'],
    ];
    var thead = '<tr>' + headers.map(function (h) { return '<th>' + h[0] + '</th>'; }).join('') + '</tr>';
    var body = d.price_points.map(function (pp, idx) {
      function pct(v) { return (v == null) ? '\\u2014' : Number(v).toFixed(2) + '%'; }
      var ppaY1 = (pp.ppa_revenue_by_year && pp.ppa_revenue_by_year.length)
        ? pp.ppa_revenue_by_year[0] : 0;
      var rentY1 = (pp.rooftop_rent_by_year && pp.rooftop_rent_by_year.length)
        ? pp.rooftop_rent_by_year[0] : 0;
      return "<tr data-pp='" + idx + "' class='dev-row'>"
        + '<td>' + fmtMoneyKwh(pp.ppa_price_per_kwh) + '</td>'
        + '<td>' + pct(pp.equity_irr_pct) + '</td>'
        + '<td>' + pct(pp.year1_equity_yield_pct) + '</td>'
        + '<td>' + pct(pp.avg_life_equity_yield_pct) + '</td>'
        + '<td>' + pct(pp.investor_project_irr_pct) + '</td>'
        + '<td>' + fmtMoney(pp.year1_customer_savings_aud) + '</td>'
        + '<td>' + (pp.pct_reduction_total_elec_cost * 100).toFixed(2) + '%</td>'
        + '<td>' + fmtMoney(pp.year1_greenpower_aud) + '</td>'
        + '<td>' + fmtMoney(ppaY1) + '</td>'
        + '<td>' + fmtMoney(rentY1) + '</td>'
        + '<td>' + fmtMoney(pp.debt_aud) + '</td>'
        + '<td>' + fmtMoney(pp.equity_aud) + '</td>'
        + '<td>' + pp.lvr_pct.toFixed(2) + '%</td>'
        + "<td style='text-align:center; font-weight:600; color:#1e3a8a;'>"
        + "<button class='drill-btn' type='button' data-pp='" + idx + "'>View cashflows →</button></td>"
        + '</tr>';
    }).join('');
    var tbl = document.getElementById('developer-sens');
    tbl.tHead.innerHTML = thead;
    tbl.tBodies[0].innerHTML = body;
    tbl.setAttribute('data-config', cfgId);
    Array.prototype.forEach.call(tbl.tBodies[0].rows, function (r) {
      r.addEventListener('click', function () {
        openDevDetail(cfgId, parseInt(r.getAttribute('data-pp'), 10));
      });
    });
    document.getElementById('developer-modal-notes').textContent =
      (d.notes || []).join(' ');
    document.getElementById('developer-modal').hidden = false;
  }

  function closeDevModal() {
    document.getElementById('developer-modal').hidden = true;
  }

  function fmtMoneyKwh(v) {
    if (v == null || isNaN(v)) return '\\u2014';
    return '$' + Number(v).toFixed(4) + '/kWh';
  }

  function _niceCeil(x) {
    // Round x up to a "nice" axis value: 1/2/5 × power of 10.
    if (x <= 0) return 1;
    var exp = Math.floor(Math.log10(x));
    var pow = Math.pow(10, exp);
    var n = x / pow;
    var nice = n <= 1 ? 1 : n <= 2 ? 2 : n <= 5 ? 5 : 10;
    return nice * pow;
  }

  function svgCashflowBars(values, opts) {
    /* Signed-value bar chart for annual cashflows.
       - bars: gap between (default 25% of slot width)
       - y-axis: 5 equally-spaced labels across [niceMin, niceMax]
       - x-axis: one label per bar, no wrapping
       - hover: each <rect> carries data-year + data-value; tooltip handled in JS
       opts: {title, posColor, negColor, width, height, tooltipId}            */
    opts = opts || {};
    var hasOverlay = !!(opts.overlayLine && opts.overlayLine.values && opts.overlayLine.values.length);
    var w = opts.width || 920, h = opts.height || 260;
    var ml = 64, mr = hasOverlay ? 68 : 18, mt = 30, mb = 38;
    var iw = w - ml - mr, ih = h - mt - mb;
    var n = values.length;
    if (!n) return '<p class="note">No cashflow data.</p>';

    var maxV = 0, minV = 0;
    for (var i = 0; i < n; i++) {
      var v = values[i] || 0;
      if (v > maxV) maxV = v;
      if (v < minV) minV = v;
    }
    var niceMax = _niceCeil(maxV);
    var niceMin = -_niceCeil(-minV);
    if (niceMax === 0 && niceMin === 0) { niceMax = 1; }
    var span = niceMax - niceMin;
    if (span <= 0) span = 1;
    var zeroY = mt + (niceMax / span) * ih;
    function yPos(val) { return zeroY - (val / span) * ih; }

    // Bar geometry — leave a 25% slot gap so adjacent bars are visually
    // separated; matches the user's request for "appropriate spaces".
    var slot = iw / n;
    var bw = slot * 0.7;
    var barOffset = (slot - bw) / 2;

    // Y-axis gridlines + labels at 5 equally-spaced ticks across the span.
    var nTicks = 5;
    var grid = '';
    for (var t = 0; t <= nTicks; t++) {
      var frac = t / nTicks;
      var val = niceMax - span * frac;
      var ly = mt + ih * frac;
      grid += "<line x1='" + ml + "' y1='" + ly + "' x2='" + (ml + iw) + "' y2='" + ly
            + "' stroke='" + (Math.abs(val) < 1e-6 ? '#94a3b8' : '#e2e8f0')
            + "' stroke-width='" + (Math.abs(val) < 1e-6 ? '1.4' : '1') + "'/>"
            + "<text x='" + (ml - 8) + "' y='" + (ly + 3) + "' text-anchor='end' "
            + "font-size='10' fill='#64748b'>" + fmtMoney(val) + "</text>";
    }

    // Bars + hover targets.
    var posColor = opts.posColor || '#0f766e';
    var negColor = opts.negColor || '#b91c1c';
    var bars = '';
    var labels = '';
    for (var k = 0; k < n; k++) {
      var vk = values[k] || 0;
      var x = ml + k * slot + barOffset;
      var top, height;
      if (vk >= 0) {
        top = yPos(vk);
        height = zeroY - top;
      } else {
        top = zeroY;
        height = yPos(vk) - zeroY;
      }
      if (height < 0.5) height = vk === 0 ? 0 : 0.5;
      bars += "<rect class='cf-bar' x='" + x.toFixed(2) + "' y='" + top.toFixed(2)
           + "' width='" + bw.toFixed(2) + "' height='" + height.toFixed(2)
           + "' fill='" + (vk >= 0 ? posColor : negColor)
           + "' fill-opacity='0.86'"
           + " data-year='" + k + "' data-value='" + vk + "'/>";
      // X label per bar (no rotation, small font, all bars labelled).
      var lx = ml + k * slot + slot / 2;
      labels += "<text x='" + lx.toFixed(2) + "' y='" + (h - mb + 16)
             + "' text-anchor='middle' font-size='9.5' fill='#475569'>Y" + k + "</text>";
    }

    // ---- Optional cumulative line on a secondary (right) axis ----
    var overlayEls = '';
    if (hasOverlay) {
      var ov = opts.overlayLine;
      var ovColor = ov.color || '#b45309';
      var ovVals = ov.values;
      var oMax = 0, oMin = 0;
      for (var oi = 0; oi < ovVals.length; oi++) {
        var ovv = ovVals[oi] || 0;
        if (ovv > oMax) oMax = ovv;
        if (ovv < oMin) oMin = ovv;
      }
      var oNiceMax = _niceCeil(oMax);
      var oNiceMin = -_niceCeil(-oMin);
      if (oNiceMax === 0 && oNiceMin === 0) { oNiceMax = 1; }
      var oSpan = oNiceMax - oNiceMin;
      if (oSpan <= 0) oSpan = 1;
      var y2 = function (val) { return mt + (oNiceMax - val) / oSpan * ih; };
      // Right-axis tick labels (aligned to the 5 left gridlines) in the line colour.
      var rax = '';
      for (var rt = 0; rt <= nTicks; rt++) {
        var rval = oNiceMax - oSpan * (rt / nTicks);
        var ry = mt + ih * (rt / nTicks);
        rax += "<text x='" + (ml + iw + 8) + "' y='" + (ry + 3) + "' text-anchor='start' "
             + "font-size='10' fill='" + ovColor + "'>" + fmtMoney(rval) + "</text>";
      }
      // Dashed secondary-zero line marks the payback crossing.
      var oz = y2(0);
      rax += "<line x1='" + ml + "' y1='" + oz.toFixed(2) + "' x2='" + (ml + iw)
           + "' y2='" + oz.toFixed(2) + "' stroke='" + ovColor
           + "' stroke-width='1' stroke-dasharray='4 3' opacity='0.45'/>";
      // Polyline + dots through the cumulative values at each bar centre.
      var pts = [], dots = '';
      for (var pi = 0; pi < ovVals.length; pi++) {
        var px = ml + pi * slot + slot / 2;
        var py = y2(ovVals[pi] || 0);
        pts.push(px.toFixed(2) + ',' + py.toFixed(2));
        dots += "<circle cx='" + px.toFixed(2) + "' cy='" + py.toFixed(2)
              + "' r='2.4' fill='" + ovColor + "'><title>Year " + pi + ": "
              + fmtMoney(ovVals[pi] || 0) + " (cumulative)</title></circle>";
      }
      var poly = "<polyline points='" + pts.join(' ') + "' fill='none' stroke='"
               + ovColor + "' stroke-width='2'/>";
      // Legend chip for the line.
      var lgx = ml + iw - 168, lgy = 12;
      var legend = "<line x1='" + lgx + "' y1='" + lgy + "' x2='" + (lgx + 18)
                 + "' y2='" + lgy + "' stroke='" + ovColor + "' stroke-width='2'/>"
                 + "<text x='" + (lgx + 22) + "' y='" + (lgy + 3) + "' font-size='10' fill='"
                 + ovColor + "'>" + (ov.label || 'Cumulative') + "</text>";
      overlayEls = rax + poly + dots + legend;
    }

    var titleEl = opts.title
      ? "<text x='" + (ml + iw / 2) + "' y='18' text-anchor='middle' "
        + "font-size='12' font-weight='600' fill='#1e293b'>" + opts.title + "</text>"
      : '';

    return "<svg viewBox='0 0 " + w + " " + h + "' xmlns='http://www.w3.org/2000/svg' "
         + "preserveAspectRatio='xMidYMid meet' style='width:100%; height:auto;'>"
         + titleEl + grid + bars + labels + overlayEls
         + "</svg>";
  }

  function cumulative(arr) {
    var s = 0;
    return (arr || []).map(function (v) { s += (v || 0); return s; });
  }

  function drawCashflowBars(divId, cf, opts) {
    opts = opts || {};
    var div = document.getElementById(divId);
    if (!div) return;
    // Wrap so a sibling tooltip can be positioned absolutely without
    // recomputing chart geometry.
    div.classList.add('chart-wrap');
    var ttId = divId + '-tt';
    div.innerHTML =
      svgCashflowBars(cf, opts)
      + "<div class='chart-tooltip' id='" + ttId + "'></div>";
    // Attach hover.
    var tt = document.getElementById(ttId);
    var rects = div.querySelectorAll('rect.cf-bar');
    rects.forEach(function (r) {
      r.addEventListener('mousemove', function (ev) {
        var year = r.getAttribute('data-year');
        var val = Number(r.getAttribute('data-value'));
        var bbox = div.getBoundingClientRect();
        tt.innerHTML = "<div class='tt-date'>Year " + year + "</div>"
                     + "<div class='tt-row'>"
                     + "<span><span class='swatch' style='background:"
                     + r.getAttribute('fill') + ";'></span>"
                     + (opts.title || 'Value') + "</span>"
                     + "<span class='tt-value'>" + fmtMoney(val) + "</span></div>";
        tt.style.left = (ev.clientX - bbox.left) + 'px';
        tt.style.top = (ev.clientY - bbox.top - 8) + 'px';
        tt.classList.add('visible');
      });
      r.addEventListener('mouseleave', function () {
        tt.classList.remove('visible');
      });
    });
  }

  function _cashflowTable(rows) {
    // rows = [{label, values: [...]}]; render years across columns.
    var n = 0;
    rows.forEach(function (r) { n = Math.max(n, r.values.length); });
    var head = '<tr><th>Line</th>';
    for (var y = 0; y < n; y++) {
      head += '<th>' + (y === 0 ? 'Y0' : 'Y' + y) + '</th>';
    }
    head += '<th>Total</th></tr>';
    var body = rows.map(function (r) {
      var tr = '<tr><td>' + r.label + '</td>';
      var sum = 0;
      for (var y = 0; y < n; y++) {
        var v = r.values[y] || 0;
        sum += v;
        tr += '<td style="text-align:right;">' + fmtMoney(v) + '</td>';
      }
      tr += '<td style="text-align:right;"><b>' + fmtMoney(sum) + '</b></td></tr>';
      return tr;
    }).join('');
    return {head: head, body: body};
  }

  function openDevDetail(cfgId, ppIdx) {
    var c = data.configs[cfgId];
    if (!c || !c.developer || !c.developer.feasible) return;
    var pp = c.developer.price_points[ppIdx];
    if (!pp) return;
    var ds = c.developer.debt_schedule;
    document.getElementById('developer-detail-title').textContent =
      'PPA $' + pp.ppa_price_per_kwh.toFixed(4) + '/kWh  ·  ' + c.label;

    // KPI tiles — leading with management fees and capital structure,
    // then returns, then customer view.
    function kpi(label, value, sub) {
      var subHtml = sub ? ('<div class="sub">' + sub + '</div>') : '';
      return '<div class="kpi"><div class="label">' + label + '</div>'
           + '<div class="value">' + value + '</div>' + subHtml + '</div>';
    }
    function pct(v) { return (v == null) ? '\\u2014' : Number(v).toFixed(2) + '%'; }
    var ppaY1Cust = (pp.ppa_revenue_by_year && pp.ppa_revenue_by_year.length)
      ? pp.ppa_revenue_by_year[0] : 0;
    document.getElementById('developer-detail-kpis').innerHTML = [
      kpi('Development Mgt fee',
          fmtMoney(pp.dev_fee_aud),
          pp.dev_fee_pct_of_capex.toFixed(2) + '% of capex, year 0'),
      kpi('Asset Mgt fee (Y1)',
          fmtMoney(pp.amc_year1_aud),
          pp.amc_pct_of_capex_per_year.toFixed(2) + '% p.a. of capex, CPI-escalated'),
      kpi('Rooftop rental (Y1)',
          fmtMoney((pp.rooftop_rent_by_year && pp.rooftop_rent_by_year.length)
                   ? pp.rooftop_rent_by_year[0] : 0),
          'licence fee to landlord, CPI-escalated'),
      kpi('PPA price', '$' + pp.ppa_price_per_kwh.toFixed(4) + '/kWh'),
      kpi('Equity IRR', pct(pp.equity_irr_pct), 'post-fee, pre-tax'),
      kpi('Developer Project IRR', pct(pp.investor_project_irr_pct), 'post-fee, pre-debt'),
      kpi('Y1 PPA paid by customer', fmtMoney(ppaY1Cust),
          'price × renewable kWh supplied to load'),
      kpi('Y1 customer net savings', fmtMoney(pp.year1_customer_savings_aud),
          'grid savings − PPA cost'),
      kpi('Equity required', fmtMoney(pp.equity_aud), 'capex − debt + dev fee'),
      kpi('Debt required', fmtMoney(pp.debt_aud), 'LVR ' + pp.lvr_pct.toFixed(1) + '%'),
    ].join('');

    // Bar charts.
    // PPA payments by customer (year 0 is capex year, no PPA — show as 0).
    var ppaChartSeries = [0].concat(pp.ppa_revenue_by_year);
    drawCashflowBars('developer-ppa-chart', ppaChartSeries, {
      title: 'Annual PPA payments by customer',
      posColor: '#1e3a8a', negColor: '#b91c1c',
    });
    drawCashflowBars('developer-investor-chart', pp.investor_project_cashflows, {
      title: 'Developer Project cashflow (post-fees, pre-debt)',
      posColor: '#0f766e', negColor: '#b91c1c',
      overlayLine: {
        values: cumulative(pp.investor_project_cashflows),
        color: '#b45309', label: 'Cumulative project CF',
      },
    });
    // Debt is "negative" from the borrower's perspective each year of the tenor.
    var debtForChart = pp.debt_service_cashflows.map(function (v) { return -v; });
    drawCashflowBars('developer-debt-chart', debtForChart, {
      title: 'Annual debt service (outflow shown below zero)',
      posColor: '#0f766e', negColor: '#1e3a8a',
    });
    drawCashflowBars('developer-equity-chart', pp.equity_cashflows, {
      title: 'Equity cashflow (post-fees, post-debt-service)',
      posColor: '#0f766e', negColor: '#b91c1c',
      overlayLine: {
        values: cumulative(pp.equity_cashflows),
        color: '#b45309', label: 'Cumulative equity',
      },
    });

    // Tables.
    var ppaTbl = _cashflowTable([
      {label: 'PPA payments paid by customer', values: ppaChartSeries},
    ]);
    var ppaDom = document.getElementById('developer-ppa-table');
    ppaDom.tHead.innerHTML = ppaTbl.head;
    ppaDom.tBodies[0].innerHTML = ppaTbl.body;

    var invTbl = _cashflowTable([
      {label: 'Developer Project CF', values: pp.investor_project_cashflows},
      {label: 'PPA revenue (customer payments)', values: [0].concat(pp.ppa_revenue_by_year)},
      {label: 'AMC', values: [0].concat(pp.amc_by_year.map(function (v) { return -v; }))},
      {label: 'Rooftop rental (to landlord)', values: [0].concat(pp.rooftop_rent_by_year.map(function (v) { return -v; }))},
      {label: 'Sinking fund (contribution −, balance)', values: [0].concat(pp.sinking_fund_balance_by_year)},
      {label: 'Replacement shortfall', values: [0].concat(pp.replacement_shortfall_by_year.map(function (v) { return -v; }))},
    ]);
    var invDom = document.getElementById('developer-investor-table');
    invDom.tHead.innerHTML = invTbl.head;
    invDom.tBodies[0].innerHTML = invTbl.body;

    if (ds) {
      var debtTbl = _cashflowTable([
        {label: 'Closing balance', values: [ds.principal].concat(ds.closing_balance_by_year)},
        {label: 'Interest', values: [0].concat(ds.interest_by_year)},
        {label: 'Principal repaid', values: [0].concat(ds.principal_repaid_by_year)},
        {label: 'Total payment', values: [0].concat(ds.payment_by_year)},
      ]);
      var debtDom = document.getElementById('developer-debt-table');
      debtDom.tHead.innerHTML = debtTbl.head;
      debtDom.tBodies[0].innerHTML = debtTbl.body;
    }

    var eqTbl = _cashflowTable([
      {label: 'Equity CF', values: pp.equity_cashflows},
      {label: 'Developer Project CF', values: pp.investor_project_cashflows},
      {label: 'Debt service', values: pp.debt_service_cashflows.map(function (v) { return -v; })},
    ]);
    var eqDom = document.getElementById('developer-equity-table');
    eqDom.tHead.innerHTML = eqTbl.head;
    eqDom.tBodies[0].innerHTML = eqTbl.body;

    var xlsxLine = document.getElementById('developer-detail-xlsx-line');
    if (c.xlsx_path) {
      xlsxLine.innerHTML = 'The per-config Excel workbook includes the full PPA '
        + 'sensitivity and per-year matrices (sheets <code>PPA_Sensitivity</code>, '
        + '<code>Developer_CF_by_PPA</code>, <code>Debt_Schedule</code>, '
        + '<code>Equity_CF_by_PPA</code>): '
        + "<a href='" + c.xlsx_path + "' download>" + c.xlsx_path + '</a>';
    } else {
      xlsxLine.innerHTML = '<span class="muted">No XLSX export available for this config.</span>';
    }

    document.getElementById('developer-detail-modal').hidden = false;
  }

  function closeDevDetail() {
    document.getElementById('developer-detail-modal').hidden = true;
  }

  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('button[data-config]').forEach(function (b) {
      b.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openModal(b.getAttribute('data-config'));
      });
    });
    document.querySelectorAll('button[data-config-cost]').forEach(function (b) {
      b.addEventListener('click', function (ev) {
        ev.stopPropagation();
        openCostModal(b.getAttribute('data-config-cost'));
      });
    });
    document.querySelectorAll('table.summary tbody tr[data-config]').forEach(function (r) {
      r.style.cursor = 'pointer';
      r.addEventListener('click', function () { openModal(r.getAttribute('data-config')); });
    });
    var closeBtn = document.getElementById('modal-close');
    if (closeBtn) closeBtn.addEventListener('click', closeModal);
    var costClose = document.getElementById('cost-modal-close');
    if (costClose) costClose.addEventListener('click', closeCostModal);
    document.getElementById('cfg-modal').addEventListener('click', function (e) {
      if (e.target.id === 'cfg-modal') closeModal();
    });
    var costOverlay = document.getElementById('cost-modal');
    if (costOverlay) costOverlay.addEventListener('click', function (e) {
      if (e.target.id === 'cost-modal') closeCostModal();
    });
    // Developer overlay: launch button + modal close handlers.
    var devOpen = document.getElementById('open-developer');
    if (devOpen) {
      devOpen.addEventListener('click', function () {
        var cfg = devOpen.getAttribute('data-config');
        if (cfg) openDevModal(cfg);
      });
    }
    var devClose = document.getElementById('developer-modal-close');
    if (devClose) devClose.addEventListener('click', closeDevModal);
    var devOverlay = document.getElementById('developer-modal');
    if (devOverlay) devOverlay.addEventListener('click', function (e) {
      if (e.target.id === 'developer-modal') closeDevModal();
    });
    var devDetailClose = document.getElementById('developer-detail-close');
    if (devDetailClose) devDetailClose.addEventListener('click', closeDevDetail);
    var devDetailOverlay = document.getElementById('developer-detail-modal');
    if (devDetailOverlay) devDetailOverlay.addEventListener('click', function (e) {
      if (e.target.id === 'developer-detail-modal') closeDevDetail();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape') {
        closeDevDetail(); closeDevModal();
        closeModal(); closeCostModal();
      }
    });
  });
})();
</script>
"""

# Brand-family colour literals inside the embedded chart/JS script are sourced
# from the canonical palette (wem_solar_bess_optimiser.branding) via a
# post-definition substitution pass, so the script itself stays a plain string.
_MODAL_SCRIPT = (
    _MODAL_SCRIPT
    # Debt-service chart: the "negative" bars must stay visually distinct from
    # the teal positive bars, so map this second series onto a neutral chart
    # slate rather than collapsing it onto BRAND with the positive series.
    .replace("negColor: '#1e3a8a'", f"negColor: '{CHART_SERIES[2]}'")
    .replace("#1e3a8a", BRAND)
    .replace("#0f766e", BRAND)
    .replace("#0d9488", BRAND_LIGHT)
    .replace("#eff6ff", BRAND_BG)
    .replace("#0f172a", INK)
    .replace("#64748b", MUTED)
    .replace("#e2e8f0", LINE)
    .replace("#059669", GOOD)
    .replace("#f97316", ACCENT)
    .replace("#f59e0b", ACCENT)
    .replace("#b45309", ACCENT)
    .replace("#b91c1c", BAD)
)


_SORT_SCRIPT = """
<script>
window.WEM_INIT_SORT = null;
(function () {
  function sortTable(table, colIdx, direction) {
    var tbody = table.tBodies[0];
    var allRows = Array.prototype.slice.call(tbody.rows);
    var pinned = allRows.filter(function (r) { return r.getAttribute('data-pinned') === 'true'; });
    var rows = allRows.filter(function (r) { return r.getAttribute('data-pinned') !== 'true'; });
    rows.sort(function (a, b) {
      var av = a.cells[colIdx].getAttribute('data-value');
      var bv = b.cells[colIdx].getAttribute('data-value');
      var aNum = parseFloat(av);
      var bNum = parseFloat(bv);
      var bothNumeric = !isNaN(aNum) && !isNaN(bNum);
      // Push empty-value rows to the bottom regardless of direction.
      if (av === '' && bv === '') return 0;
      if (av === '') return 1;
      if (bv === '') return -1;
      var cmp;
      if (bothNumeric) {
        cmp = aNum - bNum;
      } else {
        cmp = String(av).localeCompare(String(bv), undefined, {numeric: true});
      }
      return direction === 'asc' ? cmp : -cmp;
    });
    // Re-attach: pinned rows stay at the top.
    pinned.forEach(function (r) { tbody.appendChild(r); });
    rows.forEach(function (r) { tbody.appendChild(r); });
  }
  function init(table) {
    var headers = table.tHead.rows[0].cells;
    Array.prototype.forEach.call(headers, function (th, i) {
      th.addEventListener('click', function () {
        var current = th.classList.contains('sorted-desc') ? 'desc'
                    : th.classList.contains('sorted-asc')  ? 'asc'
                    : null;
        Array.prototype.forEach.call(headers, function (h) {
          h.classList.remove('sorted-asc', 'sorted-desc');
        });
        var next = current === 'desc' ? 'asc' : 'desc';
        sortTable(table, i, next);
        th.classList.add(next === 'asc' ? 'sorted-asc' : 'sorted-desc');
      });
      th.addEventListener('keydown', function (ev) {
        if (ev.key === 'Enter' || ev.key === ' ') { ev.preventDefault(); th.click(); }
      });
    });
    // Mark the initial server-side sort column.
    var def = table.getAttribute('data-default-sort');
    if (def) {
      Array.prototype.forEach.call(headers, function (h) {
        if (h.getAttribute('data-col') === def) h.classList.add('sorted-desc');
      });
    }
  }
  window.WEM_INIT_SORT = init;
  document.addEventListener('DOMContentLoaded', function () {
    document.querySelectorAll('table.summary').forEach(init);
  });
})();
</script>
"""


_HTML_STYLE = """
<style>
  :root {
    --brand: #1e3a8a;
    --brand-light: #3b82f6;
    --brand-bg: #eff6ff;
    --ink: #0f172a;
    --muted: #64748b;
    --line: #e2e8f0;
    --good: #047857;
    --bad: #b91c1c;
  }
  .detail-badge {
    display: inline-block;
    font-size: 10px; font-weight: 600;
    padding: 2px 7px; border-radius: 10px;
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .detail-refined { background: #dcfce7; color: #166534; }
  .detail-rough   { background: #fef3c7; color: #92400e; }
  .detail-baseline { background: #e0e7ff; color: #3730a3; }
  * { box-sizing: border-box; }
  body {
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto,
                 "Helvetica Neue", Arial, sans-serif;
    margin: 0;
    background: #f8fafc;
    color: var(--ink);
    line-height: 1.5;
  }
  .container { max-width: 1180px; margin: 0; padding: 32px 36px 56px; }
  header {
    background: linear-gradient(135deg, #1e3a8a, #2563eb);
    color: #fff;
    padding: 28px 36px;
    border-bottom: 1px solid #cbd5e1;
  }
  header h1 {
    margin: 0; font-size: 28px; font-weight: 600; letter-spacing: -0.02em;
  }
  header .meta {
    margin-top: 6px; font-size: 13px; opacity: 0.85;
  }
  h2 {
    color: var(--brand);
    margin-top: 36px; margin-bottom: 12px;
    font-size: 18px; font-weight: 600; letter-spacing: -0.01em;
    border-left: 4px solid var(--brand-light);
    padding-left: 10px;
  }
  .kpi-grid {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(200px, 1fr));
    gap: 12px;
    margin: 16px 0 8px;
  }
  .kpi {
    background: #fff;
    border: 1px solid var(--line);
    border-left: 4px solid var(--brand-light);
    border-radius: 6px;
    padding: 14px 16px;
  }
  .kpi .label {
    font-size: 11px; color: var(--muted);
    text-transform: uppercase; letter-spacing: 0.06em;
  }
  .kpi .value {
    margin-top: 4px; font-size: 22px; font-weight: 600; color: var(--ink);
    font-variant-numeric: tabular-nums;
  }
  .kpi .sub { font-size: 12px; color: var(--muted); margin-top: 2px; }
  .kpi.good { border-left-color: var(--good); }
  .kpi.bad { border-left-color: var(--bad); }
  table {
    width: 100%;
    background: #fff;
    border-collapse: separate;
    border-spacing: 0;
    font-size: 13px;
    font-variant-numeric: tabular-nums;
    border: 1px solid var(--line);
    border-radius: 6px;
    overflow: hidden;
  }
  th, td { padding: 10px 12px; text-align: right; border-bottom: 1px solid var(--line); }
  thead th {
    background: var(--brand-bg);
    color: var(--brand);
    font-weight: 600;
    text-align: right;
    border-bottom: 2px solid var(--brand-light);
    font-size: 12px;
    text-transform: uppercase;
    letter-spacing: 0.04em;
    cursor: pointer;
    user-select: none;
    position: relative;
  }
  thead th:hover { background: #dbeafe; }
  thead th .sort-ind {
    display: inline-block;
    width: 10px;
    margin-left: 6px;
    opacity: 0.5;
    font-size: 10px;
  }
  thead th.sorted-asc .sort-ind::after  { content: '▲'; }
  thead th.sorted-desc .sort-ind::after { content: '▼'; }
  thead th.sorted-asc, thead th.sorted-desc { background: #dbeafe; opacity: 1; }
  thead th.sorted-asc .sort-ind, thead th.sorted-desc .sort-ind { opacity: 1; }
  th:first-child, td:first-child { text-align: left; }
  tbody tr:hover { background: #f1f5f9; }
  tbody tr:last-child td { border-bottom: none; }
  details.assumptions-panel {
    margin: 0 0 24px;
    background: #f8fafc;
    border: 1px solid var(--line);
    border-radius: 8px;
    padding: 12px 16px;
  }
  details.assumptions-panel > summary {
    cursor: pointer;
    font-weight: 600;
    color: var(--brand);
    font-size: 14px;
    padding: 4px 0;
    list-style: none;
  }
  details.assumptions-panel > summary::-webkit-details-marker { display: none; }
  details.assumptions-panel > summary::before {
    content: '▸';
    display: inline-block;
    margin-right: 8px;
    transition: transform 0.15s;
  }
  details.assumptions-panel[open] > summary::before { transform: rotate(90deg); }
  .assumptions {
    display: grid;
    grid-template-columns: repeat(auto-fit, minmax(380px, 1fr));
    gap: 16px;
  }
  .assumptions .card {
    background: #fff; border: 1px solid var(--line); border-radius: 8px;
    padding: 16px 18px;
    box-shadow: 0 1px 2px rgba(15, 23, 42, 0.04);
  }
  .assumptions h3 {
    margin: 0 0 4px; color: var(--brand);
    font-size: 13px; text-transform: uppercase; letter-spacing: 0.06em;
  }
  .assumptions .card-blurb {
    margin: 0 0 10px; color: var(--muted); font-size: 12px; line-height: 1.4;
  }
  .assumptions dl {
    margin: 0;
    display: grid; grid-template-columns: 52% 1fr; gap: 6px 14px;
  }
  .assumptions dt { color: var(--muted); font-size: 12px; line-height: 1.4; }
  .assumptions dd {
    margin: 0; font-size: 13px; font-variant-numeric: tabular-nums;
    line-height: 1.4; color: var(--ink);
  }
  .assumptions table.inline {
    width: 100%; margin-top: 10px; font-size: 12px;
    border: 1px solid var(--line); border-radius: 4px;
  }
  .assumptions table.inline th {
    background: var(--brand-bg); color: var(--brand);
    font-size: 11px; padding: 6px 8px; cursor: default;
    text-transform: none; letter-spacing: 0;
  }
  .assumptions table.inline th:hover { background: var(--brand-bg); }
  .assumptions table.inline td { padding: 5px 8px; border-bottom: 1px solid var(--line); }
  .assumptions table.inline tbody tr:last-child td { border-bottom: none; }
  .footnote { color: var(--muted); font-size: 12px; margin-top: 24px; }

  .drill-btn {
    background: var(--brand-light); color: white; border: none;
    padding: 4px 12px; border-radius: 999px;
    font-size: 12px; cursor: pointer; font-weight: 500;
  }
  .drill-btn:hover { background: var(--brand); }
  .drill-btn.cost-btn { background: #047857; }
  .drill-btn.cost-btn:hover { background: #065f46; }
  .eligible-yes { color: #047857; font-weight: 600; }
  .eligible-no  { color: #b91c1c; font-weight: 500; }
  tbody tr.drillable { cursor: pointer; }
  tbody tr.baseline-row td {
    background: #f8fafc;
    border-top: 2px solid var(--brand-light);
    border-bottom: 2px solid var(--brand-light);
    font-weight: 500;
  }
  tbody tr.baseline-row td:first-child::before {
    content: 'BASELINE · ';
    color: var(--brand);
    font-size: 10px;
    font-weight: 700;
    letter-spacing: 0.05em;
    margin-right: 4px;
  }

  .modal-overlay {
    position: fixed; inset: 0; background: rgba(15, 23, 42, 0.55);
    display: flex; align-items: flex-start; justify-content: center;
    padding: 32px 20px; z-index: 1000; overflow-y: auto;
  }
  .modal-overlay[hidden] { display: none; }
  .modal {
    background: #fff; border-radius: 10px; max-width: 1080px; width: 100%;
    box-shadow: 0 20px 50px rgba(15, 23, 42, 0.30);
  }
  /* PPA pricing sensitivity has 13 columns — give it more horizontal room
     so the rightmost "View cashflows" button stays visible. */
  #developer-modal .modal { max-width: 1480px; }
  #developer-detail-modal .modal { max-width: 1280px; }
  #developer-sens { font-size: 12.5px; }
  #developer-sens th, #developer-sens td {
    padding: 6px 8px; white-space: nowrap;
  }
  .modal-header {
    display: flex; align-items: center; justify-content: space-between;
    padding: 16px 24px; border-bottom: 1px solid var(--line);
    background: linear-gradient(135deg, #1e3a8a, #2563eb);
    color: #fff; border-radius: 10px 10px 0 0;
  }
  .modal-header h3 { margin: 0; font-size: 16px; font-weight: 600; }
  #modal-close {
    background: transparent; color: #fff; border: none;
    font-size: 24px; line-height: 1; cursor: pointer; padding: 4px 8px;
  }
  #modal-close:hover { opacity: 0.7; }
  .modal-body { padding: 18px 24px 28px; }
  .modal-body h4 {
    color: var(--brand); margin: 22px 0 6px; font-size: 14px;
    text-transform: uppercase; letter-spacing: 0.04em;
  }
  .modal-kpis {
    display: grid; grid-template-columns: repeat(auto-fit, minmax(180px, 1fr));
    gap: 10px; margin-top: 8px;
  }
  .table-scroll { overflow-x: auto; }
  .chart {
    background: #fff; border: 1px solid var(--line); border-radius: 6px;
    padding: 10px 14px; margin-top: 6px;
  }
  .note.muted { color: var(--muted); }
  .month-controls { margin: 4px 0 8px; display: flex; align-items: center; gap: 8px; }
  .month-controls label { font-size: 12px; color: var(--muted); text-transform: uppercase; letter-spacing: 0.05em; }
  .month-controls select { padding: 4px 8px; font-size: 13px; border-radius: 4px;
    border: 1px solid var(--line); background: #fff; cursor: pointer; }

  .chart-wrap { position: relative; }
  .chart-tooltip {
    position: absolute; pointer-events: none;
    background: #0f172a; color: #fff;
    border-radius: 4px; padding: 6px 9px;
    font-size: 11px; line-height: 1.45;
    font-variant-numeric: tabular-nums;
    box-shadow: 0 4px 10px rgba(15, 23, 42, 0.35);
    white-space: nowrap;
    transform: translate(-50%, -100%);
    opacity: 0; transition: opacity 0.08s;
    z-index: 10;
  }
  .chart-tooltip.visible { opacity: 1; }
  .chart-tooltip .tt-date { font-weight: 600; margin-bottom: 2px; }
  .chart-tooltip .tt-row { display: flex; gap: 8px; justify-content: space-between; }
  .chart-tooltip .tt-row .swatch {
    display: inline-block; width: 9px; height: 9px;
    margin-right: 5px; border-radius: 2px;
    vertical-align: middle;
  }
  .chart-tooltip .tt-value { font-weight: 600; margin-left: 10px; }

  /* Developer-overlay sensitivity table — make row-click affordance obvious. */
  .dev-row { cursor: pointer; }
  .dev-row:hover { background: #eff6ff; }
  .dev-row:hover td { color: #1e3a8a; }
  .dev-row:hover .drill-btn { background: var(--brand); }

  /* Cashflow bar chart hover region: SVG <rect> elements get a subtle
     stroke on hover so the user can see which bar is being read. */
  .cf-bar { transition: fill-opacity 0.08s; }
  .cf-bar:hover { fill-opacity: 1.0; stroke: #0f172a; stroke-width: 1; }
</style>
"""

# The report stylesheet stays a plain literal (brace-escaping a whole CSS block
# is error-prone); brand-family colours are swapped in from the canonical
# palette here. Neutral slates (#cbd5e1, #f1f5f9), the indigo "baseline" badge
# and the darker green button-hover (#065f46) are intentionally left as-is.
_HTML_STYLE = (
    _HTML_STYLE
    .replace("#1e3a8a", BRAND)
    .replace("#3b82f6", BRAND_LIGHT)
    .replace("#2563eb", BRAND_LIGHT)
    .replace("#eff6ff", BRAND_BG)
    .replace("#dbeafe", BRAND_BG)
    .replace("#0f172a", INK)
    .replace("#64748b", MUTED)
    .replace("#e2e8f0", LINE)
    .replace("#f8fafc", BG)
    .replace("#047857", GOOD)
    .replace("#166534", GOOD)
    .replace("#dcfce7", GOOD_BG)
    .replace("#b91c1c", BAD)
    .replace("#fef3c7", WARN_BG)
    .replace("#92400e", WARN)
)


def _kpi(label: str, value: str, sub: str = "", tone: str = "") -> str:
    tone_cls = f" {tone}" if tone in {"good", "bad"} else ""
    sub_html = f"<div class='sub'>{sub}</div>" if sub else ""
    return (
        f"<div class='kpi{tone_cls}'>"
        f"<div class='label'>{label}</div>"
        f"<div class='value'>{value}</div>{sub_html}"
        f"</div>"
    )


def _format_value(v: Any) -> str:
    """Generic value pretty-printer used for catch-all fields."""
    if isinstance(v, bool):
        return "Yes" if v else "No"
    if isinstance(v, float):
        if abs(v) < 1e-3:
            return f"{v:.4f}"
        if abs(v) < 10:
            return f"{v:.3f}"
        return f"{v:,.2f}"
    if isinstance(v, int):
        return f"{v:,}"
    if isinstance(v, (list, dict)):
        return json.dumps(v, default=str)
    if v is None:
        return "—"
    return str(v)


# ---- Field-level humanisation ---------------------------------------------

_VOLTAGE_LABELS = {"LV": "Low voltage (LV)", "HV": "High voltage (HV)"}
_CUSTOMER_LABELS = {
    "non-residential": "Non-residential",
    "residential": "Residential",
}
_OBJECTIVE_LABELS = {
    "max_npv_savings": "Maximise NPV of savings",
    "max_renewable_with_min_irr": "Maximise renewable % subject to IRR floor",
}
_DISPATCH_LABELS = {
    "rule": "Rule-based (greedy by interval)",
    "lp": "Perfect-foresight LP",
    "match_sizing": "Match sizing dispatch",
}
_SEARCH_LABELS = {
    "sweep": "Grid sweep",
    "lp": "LP",
    "bayesian": "Bayesian optimisation",
}
_BESS_POWER_STRATEGY_LABELS = {
    "fixed_c_rate": "Fixed C-rate (kW = kWh × C-rate)",
    "fixed_kw": "Fixed kW (independent of kWh)",
    "sweep": "Swept independently",
}
_ENERGY_MODE_LABELS = {
    "flat": "Flat $/MWh",
    "tou_peak_offpeak": "TOU (peak / off-peak)",
    "tou_custom": "TOU (custom windows)",
}


def _fmt_money(v: Any) -> str:
    return f"${v:,.0f}" if isinstance(v, (int, float)) else _format_value(v)


def _fmt_pct(v: Any) -> str:
    return f"{v:.2f}%" if isinstance(v, (int, float)) else _format_value(v)


def _fmt_pct_from_fraction(v: Any) -> str:
    return f"{v*100:.2f}%" if isinstance(v, (int, float)) else _format_value(v)


def _fmt_range(v: Any) -> str:
    if isinstance(v, (list, tuple)) and len(v) == 3:
        lo, hi, step = v
        return f"{lo:g} - {hi:g} (step {step:g})"
    return _format_value(v)


def _render_dl(rows: list[tuple[str, str]]) -> str:
    items = "".join(f"<dt>{k}</dt><dd>{v}</dd>" for k, v in rows)
    return f"<dl>{items}</dl>"


def _section_tool(d: dict[str, Any]) -> str:
    rows = [
        ("Package", f"{d.get('package', '')} v{d.get('version', '')}"),
        ("Western Power price list", d.get("active_price_list_fy", "—")),
        ("Generated at", d.get("generated_at", "—")),
    ]
    return _render_dl(rows)


def _section_load(d: dict[str, Any]) -> str:
    rows: list[tuple[str, str]] = []
    if d.get("path"):
        rows.append(("Load file", str(d["path"])))
    src = d.get("source_type")
    if src:
        rows.append(("File type", f"{src} ({d.get('parser')})" if d.get("parser") else src))
    # NEM12-specific provenance.
    if d.get("nmi"):
        rows.append(("NMI", str(d["nmi"])))
    avail = d.get("available_nmis") or []
    if avail and len(avail) > 1:
        others = [n for n in avail if n != d.get("nmi")]
        if others:
            rows.append(("Other NMIs in file", ", ".join(str(n) for n in others)))
    suffixes = d.get("channel_suffixes") or []
    if suffixes:
        labelled = []
        for s in suffixes:
            u = s.upper()
            if u.startswith("E"):
                labelled.append(f"{s} (consumption)")
            elif u.startswith("B"):
                labelled.append(f"{s} (export)")
            elif u.startswith("Q"):
                labelled.append(f"{s} (reactive)")
            else:
                labelled.append(s)
        rows.append(("Channel suffixes", ", ".join(labelled)))
    # Interval coverage.
    if d.get("annual_mwh") is not None:
        rows.append(("Annual consumption", f"{d['annual_mwh']:,.1f} MWh"))
    if d.get("interval_count") is not None and d.get("interval_minutes") is not None:
        rows.append((
            "Intervals",
            f"{d['interval_count']:,} × {d['interval_minutes']} min",
        ))
    if d.get("first_interval") and d.get("last_interval"):
        rows.append(("Date range", f"{d['first_interval']} → {d['last_interval']}"))
    if not rows:
        rows.append(("Load file", "—"))
    return _render_dl(rows)


def _section_tariff(d: dict[str, Any]) -> str:
    if d.get("rt5_rt6_metered_demand_in_envelope", True):
        rt5_label = "Included (default)"
    else:
        rt5_label = "Excluded by user (load is forecast/synthetic)"
    rows = [
        ("Western Power network tariff", d.get("chosen") or "—"),
        ("Selection method", d.get("selection", "—")),
        ("RT5/RT6 metered demand tariffs", rt5_label),
    ]
    if d.get("demand_tariffs_excluded"):
        rows.append(("Demand tariffs", "All excluded by user"))
    return _render_dl(rows)


def _section_site(d: dict[str, Any]) -> str:
    pf = float(d.get("assumed_power_factor", 0) or 0)
    pf_label = (
        f"{pf:.2f} (used to estimate kVA from measured kW — override if "
        f"actual kVA data is supplied)"
        if pf
        else "—"
    )
    rows = [
        ("TNI", d.get("tni") or "—"),
        ("Voltage", _VOLTAGE_LABELS.get(d.get("voltage"), d.get("voltage", "—"))),
        ("Customer type", _CUSTOMER_LABELS.get(d.get("customer_type"), d.get("customer_type", "—"))),
        ("Power factor", pf_label),
        ("Distribution loss factor", f"{d.get('dlf', 0):.3f}"),
        ("Transmission loss factor", f"{d.get('tlf', 0):.3f}"),
    ]
    if d.get("cmd_kVA"):
        rows.append(("Contract max demand", f"{d['cmd_kVA']:,.0f} kVA"))
    if d.get("distance_to_substation_km"):
        rows.append(
            ("Distance to substation", f"{d['distance_to_substation_km']:.1f} km"),
        )
    return _render_dl(rows)


def _section_solar_profile(d: dict[str, Any]) -> str:
    source_labels = {
        "synthetic": "Synthetic (deterministic half-sine model)",
        "pvgis": "PVGIS typical year",
        "nasa_power": "NASA POWER",
        "user_csv": "User-supplied CSV",
    }
    rows = [
        ("Source", source_labels.get(d.get("source"), d.get("source", "—"))),
        ("Annual yield assumption", f"{d.get('annual_kwh_per_kw', 0):,.0f} kWh per kW DC"),
    ]
    return _render_dl(rows)


def _fmt_bess_energy_capex(d: dict[str, Any]) -> str:
    """BESS energy capex line: a flat override if set, else the tiered schedule."""
    flat = d.get("capex_bess_per_kwh")
    if flat is not None:
        return f"${flat:,.0f} per kWh"
    tier = d.get("capex_bess_tier_kwh", 400.0)
    small = d.get("capex_bess_per_kwh_small", 0)
    large = d.get("capex_bess_per_kwh_large", 0)
    return (
        f"${small:,.0f} per kWh (≤ {tier:,.0f} kWh), "
        f"${large:,.0f} per kWh (&gt; {tier:,.0f} kWh)"
    )


def _section_finance(d: dict[str, Any]) -> str:
    rows = [
        ("Project life", f"{d.get('project_life_years', 0)} years"),
        ("Discount rate", _fmt_pct_from_fraction(d.get("discount_rate", 0))),
        ("Solar capex", f"${d.get('capex_solar_per_kw', 0):,.0f} per kW DC"),
        ("BESS capex (all-in)", _fmt_bess_energy_capex(d)),
        ("Balance-of-system (fixed)", _fmt_money(d.get("capex_bos_fixed", 0))),
        ("Solar O&M", f"${d.get('opex_solar_per_kw_year', 0):,.0f}/kW/year"),
        ("BESS O&M", f"${d.get('opex_bess_per_kwh_year', 0):,.0f}/kWh/year"),
        ("O&M escalation", f"{d.get('opex_escalation_pct', 0):.1f}%/year"),
        (
            "Solar SRES discount",
            f"${d.get('solar_stc_discount_per_kw', 0):,.0f}/kW (only < 100 kW)",
        ),
        (
            "BESS SRES discount",
            f"${d.get('bess_stc_price_per_certificate', 0):,.0f}/STC, CER Cheaper Home "
            "Batteries tapered deeming (eligible &le; 100 kWh; nil above)",
        ),
        (
            "BESS rebate — received",
            _fmt_bess_rebate_year(d),
        ),
    ]
    return _render_dl(rows)


def _fmt_bess_rebate_year(d: dict[str, Any]) -> str:
    """When the BESS STC rebate is assumed to be received: the BESS install /
    commissioning date, which sets the CER deeming factor and is credited
    against year-0 capex."""
    year = d.get("stc_install_year")
    month = d.get("stc_install_month")
    if year is None or month is None:
        return (
            "Year 0 at BESS commissioning (install date defaults to ~6 months "
            "after the run date; sets the CER STC deeming factor)"
        )
    return (
        f"{int(year):04d} — assumed BESS commissioning {int(year):04d}-"
        f"{int(month):02d}; credited against year-0 capex and sets the CER "
        f"STC deeming factor"
    )


def _section_optimiser(d: dict[str, Any]) -> str:
    rows = [
        ("Objective", _OBJECTIVE_LABELS.get(d.get("objective"), d.get("objective", "—"))),
        ("Search strategy", _SEARCH_LABELS.get(d.get("search_strategy"), d.get("search_strategy", "—"))),
        ("Solar sweep (kW DC)", _fmt_range(d.get("solar_kw_range"))),
        ("BESS sweep (kWh)", _fmt_range(d.get("bess_kwh_range"))),
        (
            "BESS power strategy",
            _BESS_POWER_STRATEGY_LABELS.get(
                d.get("bess_power_strategy"), d.get("bess_power_strategy", "—"),
            ),
        ),
        ("BESS C-rate (default)", f"C/{int(1 / max(d.get('bess_c_rate', 0.5), 1e-9))}"),
        ("Solar DC/AC ratio", f"{d.get('dc_ac_ratio', 0):.2f}"),
        (
            "Dispatch model",
            _DISPATCH_LABELS.get(d.get("sizing_dispatch"), d.get("sizing_dispatch", "—")),
        ),
        ("IRR floor (renewable objective)", _fmt_pct_from_fraction(d.get("min_irr_for_renewable_obj", 0))),
    ]
    if d.get("sizing_dispatch") == "lp":
        rows[-1:-1] = [
            ("LP battery charging",
             "solar or grid, whichever costs less" if d.get("lp_grid_charge", False)
             else "solar surplus only"),
            ("LP price signal",
             "volumetric stack + network TOU energy and demand + IRCR peaks"
             if d.get("lp_network_signal", False)
             else "volumetric stack + IRCR peaks"),
        ]
    return _render_dl(rows)


def _section_cost_stack(d: dict[str, Any]) -> str:
    gim = float(d.get("grid_import_cost_multiplier", 1.0) or 1.0)
    if abs(gim - 1.0) < 1e-9:
        gim_label = "1.00× (base case — no stress)"
    else:
        delta_pct = (gim - 1.0) * 100.0
        sign = "+" if delta_pct >= 0 else ""
        gim_label = (
            f"{gim:.2f}× ({sign}{delta_pct:.1f}% on every grid-import "
            f"component — energy, network, IRCR, ESS, market fees, LGC, "
            f"STC, renewable product, losses uplift; export revenue not scaled)"
        )
    rows = [
        (
            "Grid-import cost sensitivity",
            gim_label,
        ),
        (
            "Energy pricing mode",
            _ENERGY_MODE_LABELS.get(d.get("energy_mode"), d.get("energy_mode", "—")),
        ),
        (
            "Losses (DLF × TLF) applied to volumetric",
            "Yes" if d.get("losses_apply_dlf_tlf") else "No",
        ),
        ("STC phaseout year", d.get("stc", {}).get("phaseout_year", "—")),
        ("IRCR mode", d.get("ircr_mode", "—")),
        ("IRCR window-proxy top-N", d.get("ircr_window_proxy_top_n", "—")),
        (
            "IRCR peak window",
            f"{d.get('ircr_window_start', '17:00')}–{d.get('ircr_window_end', '19:00')} "
            "(Hot Season weekdays)",
        ),
    ]
    # Headline prices — energy (per TOU window), LGC, STC and GreenPower.
    for ep in (d.get("energy_prices") or []):
        esc = ep.get("escalation_pct") or 0.0
        rows.append((
            f"Energy price — {ep.get('name', '—')}",
            f"${ep.get('rate_per_mwh', 0):,.2f}/MWh "
            f"(FY{ep.get('base_fy_end', '—')}, +{esc:.1f}%/yr)",
        ))
    lgc_p = d.get("lgc_price") or {}
    if lgc_p.get("per_certificate") is not None:
        rows.append((
            "LGC price",
            f"${lgc_p['per_certificate']:,.2f}/certificate "
            f"(CY{lgc_p.get('base_cy', '—')}, RPP {lgc_p.get('rpp_pct', 0):.2f}%)",
        ))
    stc_p = d.get("stc_price") or {}
    if stc_p.get("per_certificate") is not None:
        rows.append((
            "STC price",
            f"${stc_p['per_certificate']:,.2f}/certificate "
            f"(CY{stc_p.get('base_cy', '—')}, STP {stc_p.get('stp_pct', 0):.2f}%)",
        ))
    gp = d.get("greenpower") or {}
    if gp.get("premium_per_kwh") is not None:
        gp_esc = gp.get("escalation_pct") or 0.0
        rows.append((
            "GreenPower cost",
            f"${gp['premium_per_kwh']:.5f}/kWh "
            f"(${gp.get('premium_per_mwh', 0):,.2f}/MWh, {gp.get('mode', '—')}, "
            f"+{gp_esc:.1f}%/yr)",
        ))
    else:
        rows.append(("Renewable product", d.get("renewable_product", "—")))
    body = _render_dl(rows)
    ircr_rates = d.get("ircr_rates_by_cap_year") or []
    if ircr_rates:
        rate_rows = "".join(
            f"<tr><td>{r['cap_year_end']}</td>"
            f"<td style='text-align:right'>${r['rcp_aud_per_mw_year']:,.0f}</td>"
            f"<td style='text-align:right'>{r['tdl']:.4f}</td>"
            f"<td style='text-align:right'>{r['total']:.4f}</td>"
            f"<td style='text-align:right'>{r['srcc_pct']:.2f}%</td></tr>"
            for r in ircr_rates
        )
        body += (
            "<table class='inline'><thead><tr>"
            "<th>Cap-year end</th><th>RCP $/MW-yr</th><th>TDL</th>"
            "<th>Total</th><th>SRCC</th></tr></thead>"
            f"<tbody>{rate_rows}</tbody></table>"
        )
    windows = d.get("energy_tou_windows") or []
    if windows:
        win_rows = "".join(
            f"<tr><td>{w['name']}</td><td>{w['start']}–{w['end']}</td>"
            f"<td style='text-align:right'>{w['days']}</td></tr>"
            for w in windows
        )
        body += (
            "<table class='inline'><thead><tr>"
            "<th>TOU window</th><th>Hours</th><th>Days</th></tr></thead>"
            f"<tbody>{win_rows}</tbody></table>"
        )
    return body


def _section_system_assumptions(d: dict[str, Any]) -> str:
    """Render the YAML system_assumptions block as a friendly table."""
    rows: list[tuple[str, str]] = []
    solar = d.get("solar", {}) or {}
    bess = d.get("bess", {}) or {}
    if "degradation_pct_per_year" in solar:
        rows.append(
            ("Solar degradation", f"{solar['degradation_pct_per_year']:.2f}%/year"),
        )
    if "soiling_and_other_derate" in solar:
        rows.append(
            (
                "Solar soiling/derate",
                f"{solar['soiling_and_other_derate']*100:.1f}% of nameplate",
            ),
        )
    if "rte_round_trip" in bess:
        rrt = float(bess["rte_round_trip"])
        rows.append((
            "BESS round-trip efficiency",
            f"{rrt*100:.1f}% (one-way η = {rrt ** 0.5 * 100:.2f}%)",
        ))
    soc_min_pct = bess.get("soc_min_pct")
    soc_max_pct = bess.get("soc_max_pct")
    if soc_min_pct is not None and soc_max_pct is not None:
        usable = float(soc_max_pct) - float(soc_min_pct)
        rows.append((
            "BESS SoC bounds",
            f"{soc_min_pct:.0f}% – {soc_max_pct:.0f}% ({usable:.0f}% usable)",
        ))
    if "degradation_pct_per_year" in bess:
        rows.append((
            "BESS degradation",
            f"{bess['degradation_pct_per_year']:.2f}%/year",
        ))
    if not rows:
        return "<p class='card-blurb'>No standard assumptions supplied.</p>"
    return _render_dl(rows)


_ASSUMPTIONS_SECTIONS = [
    ("Tool & metadata", "tool", _section_tool,
     "Software version and date the report was generated."),
    ("Load profile", "load", _section_load,
     "The 30-minute interval series this report was built on."),
    ("Network tariff (Western Power)", "tariff", _section_tariff,
     "Cheapest eligible non-residential Western Power network tariff for the load. Override at the CLI."),
    ("Site", "site", _section_site,
     "Connection-point context fed into the cost-stack."),
    ("Solar profile", "solar_profile", _section_solar_profile,
     "How year-1 PV output was generated before scaling to each candidate system size."),
    ("System standard assumptions", "system_assumptions", _section_system_assumptions,
     "Physical model defaults for solar and BESS (degradation, RTE, SoC bounds). Editable in the cost-stack YAML."),
    ("Finance", "finance", _section_finance,
     "Capex, O&M, escalation and discounting used to compute NPV/IRR/payback."),
    ("Optimiser sweep", "optimiser", _section_optimiser,
     "The (solar kW × BESS kWh) grid that was evaluated."),
    ("Cost stack", "cost_stack_summary", _section_cost_stack,
     "Components stacked into every dollar of grid-import cost."),
]


_AZIMUTH_COMPASS = {
    0: "North", 45: "North-East", 90: "East", 135: "South-East",
    180: "South", 225: "South-West", 270: "West", 315: "North-West",
    360: "North",
}


def _azimuth_compass_label(deg: Any) -> str:
    try:
        d = int(deg)
    except (TypeError, ValueError):
        return str(deg)
    # Snap to nearest cardinal/intercardinal for the friendly label.
    nearest = min(_AZIMUTH_COMPASS.keys(), key=lambda k: abs(k - (d % 360)))
    return f"{d}° ({_AZIMUTH_COMPASS[nearest]})"


def _humanise_extra(extra: dict[str, Any]) -> list[tuple[str, str]]:
    """Convert raw snake_case extras into friendly label / value pairs."""
    rows: list[tuple[str, str]] = []

    # Solar profile provenance — common case.
    if "solar_profile_file" in extra:
        rows.append(("Solar profile source", "User-supplied Helioscope CSV"))
        rows.append(("Solar profile file", str(extra["solar_profile_file"])))
        if "solar_profile_base_kwp" in extra:
            rows.append((
                "Solar profile base kWp",
                f"{float(extra['solar_profile_base_kwp']):,.0f} kWp DC",
            ))
    if "solar_azimuth_deg_used" in extra:
        rows.append(("Solar profile source", "Helioscope azimuth library"))
        used = extra.get("solar_azimuth_deg_used")
        rows.append(("Solar azimuth (used)", _azimuth_compass_label(used)))
        requested = extra.get("solar_azimuth_deg_requested")
        if requested is not None and int(requested) != int(used):
            rows.append((
                "Solar azimuth (requested)",
                _azimuth_compass_label(requested) + " — rounded to nearest folder",
            ))

    # Fallback: anything we haven't humanised yet, leave but tidied.
    known = {
        "solar_profile_file", "solar_profile_base_kwp",
        "solar_azimuth_deg_used", "solar_azimuth_deg_requested",
    }
    for k, v in extra.items():
        if k in known:
            continue
        # Title-case the key and replace underscores with spaces.
        label = k.replace("_", " ").strip().capitalize()
        rows.append((label, _format_value(v)))
    return rows


def _assumptions_cards_html(a: dict[str, Any]) -> str:
    cards = []
    for title, key, renderer, blurb in _ASSUMPTIONS_SECTIONS:
        if key not in a:
            continue
        cards.append(
            f"<div class='card'>"
            f"<h3>{title}</h3>"
            f"<p class='card-blurb'>{blurb}</p>"
            f"{renderer(a[key])}"
            f"</div>"
        )
    if "extra" in a and a["extra"]:
        if isinstance(a["extra"], dict):
            rows = _humanise_extra(a["extra"])
        else:
            rows = [("Notes", _format_value(a["extra"]))]
        cards.append(
            f"<div class='card'>"
            f"<h3>Solar profile detail</h3>"
            f"<p class='card-blurb'>How year-1 PV output was sourced for this run.</p>"
            f"{_render_dl(rows)}"
            f"</div>"
        )
    return f"<div class='assumptions'>{''.join(cards)}</div>"


def _render_html(
    sweep_result, project_start, summary: pd.DataFrame,
    assumptions: dict[str, Any] | None = None,
    drilldown: dict[str, Any] | None = None,
) -> str:
    best = sweep_result.best_by_objective
    grid_mwh, renew_mwh, total_mwh = _energy_breakdown(best)
    gen_mwh, exp_mwh, absorbed_mwh, absorb_pct = _renewable_absorption(best)

    # Discount rate disclosure: pull from assumptions if available, else default.
    finance_assumptions = (assumptions or {}).get("finance", {})
    raw_dr = finance_assumptions.get("discount_rate")
    discount_rate_pct = float(raw_dr) * 100.0 if raw_dr is not None else 10.5
    dr_label = f"{discount_rate_pct:.1f}%"

    irr_str = f"{(best.irr or 0)*100:.1f}%" if best.irr is not None else "—"
    payback_str = (
        f"{best.payback_years:.1f} yr" if best.payback_years is not None else "no payback"
    )
    project_life = len(best.savings_by_year) if best.savings_by_year else 0
    npv_tone = "good" if best.npv_aud > 0 else "bad"

    absorb_value = f"{absorb_pct:.1f}%" if absorb_pct is not None else "N/A"
    absorb_sub = (
        f"{absorbed_mwh:,.1f} MWh of {gen_mwh:,.1f} MWh generated"
        if absorb_pct is not None else "no solar in this config"
    )
    # Baseline grid-import cost — project-level constant, surfaced so the
    # reader can see what the no-system year actually costs alongside the
    # sized-system savings.
    baseline_total_kwh = total_mwh * 1000.0
    avg_baseline_per_kwh = (
        best.year1.baseline_cost_year1 / baseline_total_kwh
        if baseline_total_kwh > 1.0 else None
    )
    baseline_pkwh_str = (
        f"${avg_baseline_per_kwh:.4f}/kWh"
        if avg_baseline_per_kwh is not None else "—"
    )
    kpis = (
        f"<div class='kpi-grid'>"
        f"{_kpi('Solar PV', f'{best.year1.solar.dc_kw:,.0f} kW DC', f'{best.year1.solar.inverter_kw:,.0f} kW AC inverter')}"
        f"{_kpi('Battery (BESS)', f'{best.year1.bess.energy_kwh:,.0f} kWh', f'{best.year1.bess.power_kw:,.0f} kW power')}"
        f"{_kpi('NPV (project life)', f'${best.npv_aud:,.0f}', f'over {project_life} years @ {dr_label} discount rate', tone=npv_tone)}"
        f"{_kpi('IRR', irr_str, f'Payback: {payback_str}')}"
        f"{_kpi('Renewable share (yr-1)', f'{best.year1.renewable_penetration_year1:.1f}%', f'{renew_mwh:,.1f} MWh of {total_mwh:,.1f} MWh load')}"
        f"{_kpi('Renewable absorption', absorb_value, absorb_sub)}"
        f"{_kpi('Grid import (yr-1)', f'{grid_mwh:,.1f} MWh', f'down from {total_mwh:,.1f} MWh')}"
        f"{_kpi('IRCR capacity', f'{best.year1.ircr_capacity_mw:.3f} MW', 'AEMO Reserve Capacity allocation')}"
        f"{_kpi('WP network tariff', best.year1.tariff or '—', 'auto-selected cheapest eligible non-residential')}"
        f"{_kpi('Year-1 savings', f'${best.year1.savings_year1:,.0f}', f'baseline ${best.year1.baseline_cost_year1:,.0f}')}"
        f"{_kpi('Baseline grid import cost (yr-1)', f'${best.year1.baseline_cost_year1:,.0f}', f'{baseline_pkwh_str} on {total_mwh:,.1f} MWh — no-system bill')}"
        f"</div>"
        f"<p class='note'><button class='drill-btn' type='button' "
        f"data-config='{best.year1.config_id}'>View full cashflow model -></button> "
        f"or click any row below.</p>"
    )

    rows_html = _fmt_summary_html(summary, discount_rate_pct=discount_rate_pct)

    assumptions_html = ""
    if assumptions:
        # Highlight a non-default grid-import multiplier in the summary
        # line so the reviewer doesn't have to expand the panel to see it.
        gim = float(
            (assumptions.get("cost_stack_summary") or {})
            .get("grid_import_cost_multiplier", 1.0) or 1.0
        )
        if abs(gim - 1.0) < 1e-9:
            gim_summary = ""
        else:
            delta = (gim - 1.0) * 100.0
            sign = "+" if delta >= 0 else ""
            gim_summary = (
                f" · <span style='color:{BAD};font-weight:600;'>"
                f"Grid-import cost sensitivity: {sign}{delta:.1f}%</span>"
            )
        assumptions_html = (
            f"<details class='assumptions-panel' open>"
            f"<summary>Run assumptions — click to collapse{gim_summary}</summary>"
            f"<p class='note muted' style='margin:4px 0 14px;'>"
            f"Every input that fed this report. Per-site values (load file, "
            f"NMI, tariff) appear in the cards below; the multiplier on grid-"
            f"import costs (if any) is shown in the Cost stack card.</p>"
            f"{_assumptions_cards_html(assumptions)}"
            f"</details>"
        )

    footer = (
        f"<p class='footnote'>"
        f"Network charges per Western Power {ACTIVE_FY_PRICE_LIST} Price List, "
        f"effective 1 July 2025. "
        f"Generated by <code>wem_solar_bess_optimiser v{__version__}</code> "
        f"on {datetime.now().isoformat(timespec='seconds')}."
        f"</p>"
    )

    drill_json = json.dumps(drilldown or {}, default=str)
    return (
        f"<!doctype html><html><head><meta charset='utf-8'>"
        f"<title>WEM Solar+BESS Optimiser report</title>{_HTML_STYLE}</head><body>"
        f"<header>"
        f"<h1>WEM Solar + BESS sizing report</h1>"
        f"<div class='meta'>Project start: {project_start.date()} · "
        f"Project life: {project_life} years · "
        f"Configs evaluated: {len(sweep_result.configs)}</div>"
        f"</header>"
        f"<div class='container'>"
        f"{assumptions_html}"
        f"<h2>Best configuration</h2>{kpis}"
        f"<h2>All configurations</h2>"
        f"<p class='note'>NPV is calculated over a {project_life}-year project life at a "
        f"<b>{dr_label} real discount rate</b>. Default sort is by <b>Self-funded IRR</b> "
        f"(highest first); click any column header to re-sort — useful columns include "
        f"<b>NPV</b>, <b>Renewable %</b>, <b>Absorption %</b>, and <b>Payback</b>. "
        f"Click a row or any <b>View</b> button to open the per-year cashflow drill-down. "
        f"The <b>Dev. PPA min/max</b> and <b>Dev. feasible?</b> columns come from the "
        f"stage-2 developer overlay (see the explanation immediately below).</p>"
        f"<details class='note' style='margin:6px 0 14px; padding:8px 12px; "
        f"background:{BG}; border-left:3px solid {BRAND};'>"
        f"<summary style='cursor:pointer; font-weight:600;'>Two IRRs: Self-funded "
        f"Project IRR (stage 1) vs Developer Project IRR (stage 2)</summary>"
        f"<p style='margin:6px 0 0;'><b>Self-funded Project IRR</b> (the "
        f"<code>Self-funded IRR</code> column above) is the return if the host customer "
        f"funds the capex themselves and keeps every dollar of grid-cost savings. "
        f"Cashflows are <code>savings − OPEX</code> over the project life.</p>"
        f"<p style='margin:6px 0 0;'><b>Developer Project IRR</b> (shown in each config's "
        f"PPA pricing overlay) is the return to a third-party developer who funds capex, "
        f"charges a $/kWh PPA on renewable energy supplied to load, takes a development "
        f"fee + annual asset-management fee, and replaces the battery from a sinking fund. "
        f"It is post-fees, pre-debt, pre-tax. The <b>Equity IRR</b> inside the overlay "
        f"is post-debt-service.</p>"
        f"<p style='margin:6px 0 0;'>The two IRRs answer different questions: "
        f"stage 1 = <i>is the system itself economic?</i>; "
        f"stage 2 = <i>given it's economic, can a developer build it and earn an "
        f"acceptable return while still leaving the customer with savings?</i></p>"
        f"</details>"
        f"<details class='note' style='margin:6px 0 14px; padding:8px 12px; "
        f"background:{BG}; border-left:3px solid {BRAND};'>"
        f"<summary style='cursor:pointer; font-weight:600;'>Dispatch &amp; "
        f"export accounting</summary>"
        f"<p style='margin:6px 0 0;'><b>BESS dispatch</b> is rule-based by "
        f"default (see <code>dispatch</code> in the assumptions card). The "
        f"rule each 30-min interval: <i>charge the BESS from any surplus "
        f"solar after meeting load; otherwise discharge to load when load "
        f"exceeds solar</i>. SoC bounds, round-trip efficiency and "
        f"per-interval power limits come from the system standard "
        f"assumptions. No grid-charging by default (BESS stays on-site "
        f"solar). LP dispatch can be enabled with <code>--dispatch lp</code> "
        f"for perfect-foresight benchmarking.</p>"
        f"<p style='margin:6px 0 0;'><b>Solar export</b> in the outputs "
        f"(<code>solar_exported_mwh</code>, <code>grid_export_mwh</code>) is "
        f"the volume of solar that the BESS could not absorb and the load "
        f"did not consume — this is energy <em>physically pushed to the "
        f"grid</em>. We <em>do not</em> curtail solar generation when "
        f"export prices are low or when an export limit is binding: the "
        f"model exports it all and credits it at the configured feed-in "
        f"rate (default $0/MWh). On a real site, some of this would either "
        f"be curtailed at the inverter (export limit) or lost to "
        f"clipping — a simplification we've taken because it's conservative "
        f"for NPV (exports are revenue-positive at any FiT &gt; 0).</p>"
        f"</details>"
        f"{rows_html}"
        f"{footer}"
        f"</div>"
        f"{_MODAL_HTML_TEMPLATE}"
        f"{_COST_MODAL_HTML}"
        f"<script>window.WEM_DRILLDOWN={drill_json};</script>"
        f"{_SORT_SCRIPT}"
        f"{_MODAL_SCRIPT}"
        f"</body></html>"
    )


# ---------------------------------------------------------------------------
# PDF report
# ---------------------------------------------------------------------------


def _render_pdf(
    path: Path, sweep_result, project_start, summary: pd.DataFrame,
    assumptions: dict[str, Any] | None = None,
) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4, landscape
    from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, KeepTogether,
    )

    styles = getSampleStyleSheet()
    h1 = ParagraphStyle(
        "h1", parent=styles["Heading1"],
        textColor=colors.HexColor(BRAND),
        fontName="Helvetica-Bold", fontSize=18, spaceAfter=4,
    )
    h2 = ParagraphStyle(
        "h2", parent=styles["Heading2"],
        textColor=colors.HexColor(BRAND),
        fontName="Helvetica-Bold", fontSize=12, spaceBefore=14, spaceAfter=6,
    )
    body = ParagraphStyle("body", parent=styles["BodyText"], fontSize=9, leading=12)
    cell_body = ParagraphStyle(
        "cell_body", parent=styles["BodyText"], fontSize=7.5, leading=9.5,
    )
    muted = ParagraphStyle(
        "muted", parent=body, textColor=colors.HexColor(MUTED), fontSize=8,
    )

    # Landscape A4 = 297×210 mm. With 14mm margins → 269mm usable width,
    # enough to fit the 8-column top-configs table at readable font size.
    doc = SimpleDocTemplate(
        str(path), pagesize=landscape(A4),
        leftMargin=14 * mm, rightMargin=14 * mm,
        topMargin=14 * mm, bottomMargin=14 * mm,
        title="WEM Solar+BESS report",
    )
    page_w = landscape(A4)[0] - 28 * mm  # usable content width
    elements: list = []

    best = sweep_result.best_by_objective
    grid_mwh, renew_mwh, total_mwh = _energy_breakdown(best)
    project_life = len(best.savings_by_year) if best.savings_by_year else 0
    irr_str = f"{(best.irr or 0)*100:.1f}%" if best.irr is not None else "—"
    payback_str = (
        f"{best.payback_years:.1f} yr" if best.payback_years is not None else "—"
    )

    elements.append(Paragraph("WEM Solar + BESS sizing report", h1))
    elements.append(Paragraph(
        f"Project start {project_start.date()} · "
        f"{project_life}-year horizon · "
        f"Configs evaluated: {len(sweep_result.configs)}",
        muted,
    ))

    # ---- KPIs as a 2-col table ----
    elements.append(Paragraph("Best configuration", h2))
    kpi_rows = [
        ["Solar", f"{best.year1.solar.dc_kw:,.0f} kW DC"],
        ["BESS", f"{best.year1.bess.energy_kwh:,.0f} kWh / {best.year1.bess.power_kw:,.0f} kW"],
        ["Tariff", best.year1.tariff or "—"],
        ["NPV", f"${best.npv_aud:,.0f}"],
        ["IRR", irr_str],
        ["Payback", payback_str],
        ["Year-1 savings", f"${best.year1.savings_year1:,.0f}"],
        ["Year-1 baseline cost", f"${best.year1.baseline_cost_year1:,.0f}"],
        ["Renewable share (yr-1)", f"{best.year1.renewable_penetration_year1:.1f}%"],
        ["Grid import (yr-1)", f"{grid_mwh:,.1f} MWh"],
        ["Renewable supplied (yr-1)", f"{renew_mwh:,.1f} MWh"],
        ["Total load (check)", f"{total_mwh:,.1f} MWh"],
        ["IRCR capacity", f"{best.year1.ircr_capacity_mw:.3f} MW"],
        ["Capex", f"${best.capex_aud:,.0f}"],
    ]
    t = Table(kpi_rows, colWidths=[55 * mm, 105 * mm])
    t.setStyle(TableStyle([
        ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.25, colors.HexColor(LINE)),
        ("BACKGROUND", (0, 0), (0, -1), colors.HexColor(BRAND_BG)),
        ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor(BRAND)),
        ("FONTNAME", (0, 0), (0, -1), "Helvetica-Bold"),
        ("FONTNAME", (1, 0), (1, -1), "Helvetica"),
        ("FONTSIZE", (0, 0), (-1, -1), 9),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("LEFTPADDING", (0, 0), (-1, -1), 8),
        ("RIGHTPADDING", (0, 0), (-1, -1), 8),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    elements.append(t)

    # ---- Top configs table ----
    elements.append(Paragraph(f"Top {min(10, len(summary))} configurations", h2))
    cfg_cols = [
        "solar_dc_kw", "bess_kwh", "grid_import_mwh", "renewable_supplied_mwh",
        "npv_aud", "irr_pct", "payback_years", "ircr_capacity_mw",
    ]
    available = [c for c in cfg_cols if c in summary.columns]
    head = [_PRETTY_HEADER_NAMES.get(c, c) for c in available]
    body_rows: list[list[str]] = []
    for _, row in summary.head(10).iterrows():
        rendered: list[str] = []
        for c in available:
            v = row[c]
            fmt = _NUMERIC_COL_FORMATTERS.get(c, lambda x: str(x))
            if pd.notna(v):
                rendered.append(fmt(v))
            elif c == "solar_absorption_pct":
                rendered.append("N/A")
            else:
                rendered.append("—")
        body_rows.append(rendered)
    # Spread the 8 columns evenly across the landscape page so the table
    # never overflows the right margin even on long-named tariffs.
    t2_col_w = page_w / max(1, len(available))
    t2 = Table([head] + body_rows, colWidths=[t2_col_w] * len(available), repeatRows=1)
    t2.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor(BRAND_BG)),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.HexColor(BRAND)),
        ("FONTNAME", (0, 0), (-1, 0), "Helvetica-Bold"),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("ALIGN", (0, 0), (-1, -1), "LEFT"),
        ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
        ("BOX", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("INNERGRID", (0, 0), (-1, -1), 0.2, colors.HexColor(LINE)),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1), [colors.white, colors.HexColor(BG)]),
        ("TOPPADDING", (0, 0), (-1, -1), 4),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 4),
    ]))
    elements.append(t2)

    # ---- Assumptions ----
    if assumptions:
        elements.append(Paragraph("Assumptions", h2))
        for title, key in (
            ("Tool", "tool"), ("Load", "load"), ("Tariff", "tariff"),
            ("Site", "site"), ("Solar profile", "solar_profile"),
            ("Finance", "finance"), ("Optimiser sweep", "optimiser"),
            ("Cost stack", "cost_stack_summary"),
        ):
            payload = assumptions.get(key)
            if not payload:
                continue
            # Wrap long values (paths, JSON blobs) in a Paragraph so they
            # word-wrap inside the cell instead of running off the page.
            rows_a = [
                [Paragraph(str(k), cell_body), Paragraph(_format_value(v), cell_body)]
                for k, v in payload.items()
            ]
            if not rows_a:
                continue
            # Two-column layout: 35 % label / 65 % value, scaled to the
            # usable landscape page width.
            label_w = page_w * 0.35
            value_w = page_w * 0.65
            block = [
                Paragraph(f"<b>{title}</b>", body),
                Table(rows_a, colWidths=[label_w, value_w], style=TableStyle([
                    ("BOX", (0, 0), (-1, -1), 0.3, colors.HexColor("#cbd5e1")),
                    ("INNERGRID", (0, 0), (-1, -1), 0.2, colors.HexColor(LINE)),
                    ("BACKGROUND", (0, 0), (0, -1), colors.HexColor(BRAND_BG)),
                    ("TEXTCOLOR", (0, 0), (0, -1), colors.HexColor(BRAND)),
                    ("FONTSIZE", (0, 0), (-1, -1), 7.5),
                    ("ALIGN", (1, 0), (1, -1), "LEFT"),
                    ("VALIGN", (0, 0), (-1, -1), "MIDDLE"),
                    ("LEFTPADDING", (0, 0), (-1, -1), 6),
                    ("RIGHTPADDING", (0, 0), (-1, -1), 6),
                    ("TOPPADDING", (0, 0), (-1, -1), 2.5),
                    ("BOTTOMPADDING", (0, 0), (-1, -1), 2.5),
                ])),
                Spacer(1, 4),
            ]
            elements.append(KeepTogether(block))

    # ---- Footer ----
    elements.append(Spacer(1, 8))
    elements.append(Paragraph(
        f"Network charges per Western Power {ACTIVE_FY_PRICE_LIST} Price List, "
        f"effective 1 July 2025. Generated by wem_solar_bess_optimiser v{__version__} "
        f"on {datetime.now().isoformat(timespec='seconds')}.",
        muted,
    ))

    doc.build(elements)
