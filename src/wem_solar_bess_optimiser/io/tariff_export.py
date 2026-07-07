"""Standalone tariff-selection report bundle (HTML / PDF / CSV / JSON).

The sizing sweep's exporters embed tariff alternatives inside the full
report; this module gives the *standalone* "optimise WP network tariff"
function its own bundle. The pure presentation helpers
(:func:`build_candidate_rows`, :func:`format_summary`, :func:`chosen_cost`)
were lifted from ``scripts/select_tariff.py`` so the TUI script, the CLI and
the web app share one implementation.
"""

from __future__ import annotations

import csv
import datetime as _dt
import html
import json
from dataclasses import asdict
from pathlib import Path
from typing import Optional

import pandas as pd

from ..cost_stack.tariff_selection import TariffSelectionResult
from ..domain.types import SiteStandingData
from .exporters import _HTML_STYLE

# ---------------------------------------------------------------------------
# Pure helpers (shared with scripts/select_tariff.py)
# ---------------------------------------------------------------------------


def chosen_cost(result: TariffSelectionResult) -> Optional[float]:
    return next(
        (c.annual_aud for c in result.candidates
         if c.code == result.chosen and c.annual_aud is not None),
        None,
    )


def build_candidate_rows(
    result: TariffSelectionResult,
) -> list[tuple[str, str, str, str]]:
    """Return ``[(tariff, eligible, annual_$, note)]`` for the results table.

    Priced candidates come first, cheapest → dearest, with the winner tagged.
    Ineligible / un-priced candidates follow, each annotated with its reason.
    """
    priced = sorted(
        (c for c in result.candidates if c.annual_aud is not None),
        key=lambda c: c.annual_aud,
    )
    unpriced = [c for c in result.candidates if c.annual_aud is None]
    rows: list[tuple[str, str, str, str]] = []
    for c in priced:
        note = "<- cheapest" if c.code == result.chosen else ""
        rows.append((c.code, "yes", f"${c.annual_aud:,.0f}", note))
    for c in unpriced:
        rows.append((c.code, "yes" if c.eligible else "no", "—", c.reason))
    return rows


def format_summary(
    series: pd.Series, result: TariffSelectionResult,
) -> tuple[str, str]:
    """Return ``(headline, detail)`` plain-text lines summarising the outcome."""
    ls = result.load_summary
    src = series.attrs.get("source_type", "?")
    nmi = series.attrs.get("nmi")
    days = (series.index.max() - series.index.min()).days + 1
    cost = chosen_cost(result)
    if result.chosen and cost is not None:
        headline = f"Cheapest eligible tariff: {result.chosen}  -  ${cost:,.0f}/yr"
    elif result.chosen:
        # `select_cheapest_tariff` returns its fallback code when nothing priced
        # out; that tariff is NOT eligible here, so don't call it "cheapest".
        headline = (
            f"No eligible priced tariff; fallback {result.chosen} not costed "
            "(check voltage / RT5-RT6 / demand thresholds)."
        )
    else:
        headline = "No eligible priced tariff found (try disabling Energy-only)."
    detail = (
        f"{ls.annual_mwh:,.1f} MWh/yr, peak {ls.peak_kw:,.0f} kW "
        f"({ls.peak_kva:,.0f} kVA), FY{result.fy_end}, {days:,} days, source {src}"
    )
    if nmi:
        detail += f", NMI {nmi}"
    return headline, detail


# ---------------------------------------------------------------------------
# Bundle export
# ---------------------------------------------------------------------------


def _aud_per_kwh(annual_aud: Optional[float], annual_mwh: float) -> str:
    if annual_aud is None or annual_mwh <= 0:
        return "—"
    return f"${annual_aud / (annual_mwh * 1000.0):.4f}"


def _candidates_table_html(result: TariffSelectionResult) -> str:
    mwh = result.load_summary.annual_mwh
    body_rows = []
    for code, eligible, annual, note in build_candidate_rows(result):
        annual_aud = next(
            (c.annual_aud for c in result.candidates if c.code == code), None
        )
        cls = ' class="chosen"' if note == "<- cheapest" else ""
        note_txt = "cheapest" if note == "<- cheapest" else note
        body_rows.append(
            f"<tr{cls}><td>{html.escape(code)}</td><td>{eligible}</td>"
            f"<td class='num'>{html.escape(annual)}</td>"
            f"<td class='num'>{_aud_per_kwh(annual_aud, mwh)}</td>"
            f"<td>{html.escape(note_txt)}</td></tr>"
        )
    return (
        "<table><thead><tr><th>Tariff</th><th>Eligible</th>"
        "<th>Annual $ (AUD)</th><th>$/kWh of load</th><th>Note</th></tr></thead>"
        f"<tbody>{''.join(body_rows)}</tbody></table>"
    )


def _render_html(
    result: TariffSelectionResult, site: SiteStandingData, series: pd.Series
) -> str:
    headline, detail = format_summary(series, result)
    ls = result.load_summary
    cost = chosen_cost(result)
    generated = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")
    kpis = [
        ("Chosen tariff", result.chosen or "—"),
        ("Annual network cost", f"${cost:,.0f}" if cost is not None else "—"),
        ("Annual load", f"{ls.annual_mwh:,.1f} MWh"),
        ("Peak demand", f"{ls.peak_kw:,.0f} kW / {ls.peak_kva:,.0f} kVA"),
        ("Price list", f"FY{result.fy_end - 1}–{str(result.fy_end)[2:]}"),
    ]
    kpi_html = "".join(
        f"<div class='kpi'><div class='kpi-label'>{html.escape(k)}</div>"
        f"<div class='kpi-value'>{html.escape(v)}</div></div>"
        for k, v in kpis
    )
    site_rows = [
        ("TNI", site.tni or "—"),
        ("Voltage", site.voltage),
        ("Power factor", f"{site.assumed_power_factor:g}"),
        ("Distance to substation", f"{site.distance_to_substation_km:g} km"),
        ("Contract max demand", f"{site.cmd_kVA:g} kVA" if site.cmd_kVA else "—"),
        ("RT5/RT6 included", "yes" if result.include_rt5_rt6 else "no"),
        ("Demand tariffs excluded", "yes" if result.exclude_demand_tariffs else "no"),
    ]
    site_html = "".join(
        f"<tr><td>{html.escape(k)}</td><td>{html.escape(v)}</td></tr>"
        for k, v in site_rows
    )
    extra_style = (
        "<style>tr.chosen td { background: #dcfce7; font-weight: 600; }"
        " td.num { text-align: right; font-variant-numeric: tabular-nums; }</style>"
    )
    return f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>WP network tariff selection</title>
{_HTML_STYLE}
{extra_style}
</head>
<body>
<header>
  <h1>Western Power network tariff selection</h1>
  <div class="meta">{html.escape(detail)} &middot; generated {generated}</div>
</header>
<div class="container">
  <p><strong>{html.escape(headline)}</strong></p>
  <div class="kpi-grid">{kpi_html}</div>
  <h2>Candidate tariffs</h2>
  {_candidates_table_html(result)}
  <h2>Site inputs</h2>
  <table><tbody>{site_html}</tbody></table>
</div>
</body>
</html>
"""


def _render_pdf(
    out_path: Path,
    result: TariffSelectionResult,
    site: SiteStandingData,
    series: pd.Series,
) -> None:
    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import (
        Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle,
    )

    headline, detail = format_summary(series, result)
    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(
        str(out_path), pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title="WP network tariff selection",
    )
    story = [
        Paragraph("Western Power network tariff selection", styles["Title"]),
        Paragraph(headline, styles["Heading3"]),
        Paragraph(detail, styles["Normal"]),
        Spacer(1, 6 * mm),
    ]
    mwh = result.load_summary.annual_mwh
    data = [["Tariff", "Eligible", "Annual $ (AUD)", "$/kWh of load", "Note"]]
    chosen_row = None
    for i, (code, eligible, annual, note) in enumerate(build_candidate_rows(result), 1):
        annual_aud = next(
            (c.annual_aud for c in result.candidates if c.code == code), None
        )
        if note == "<- cheapest":
            chosen_row = i
            note = "cheapest"
        data.append([code, eligible, annual, _aud_per_kwh(annual_aud, mwh), note])
    t = Table(data, repeatRows=1)
    style = [
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("ALIGN", (2, 1), (3, -1), "RIGHT"),
        ("ROWBACKGROUNDS", (0, 1), (-1, -1),
         [colors.white, colors.HexColor("#f1f5f9")]),
    ]
    if chosen_row is not None:
        style.append(
            ("BACKGROUND", (0, chosen_row), (-1, chosen_row), colors.HexColor("#dcfce7"))
        )
    t.setStyle(TableStyle(style))
    story.append(t)
    doc.build(story)


def export_tariff_bundle(
    out_dir: Path,
    result: TariffSelectionResult,
    *,
    site: SiteStandingData,
    load: pd.Series,
) -> dict[str, str]:
    """Write report.html / report.pdf / candidates.csv / selection.json."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    (out_dir / "report.html").write_text(
        _render_html(result, site, load), encoding="utf-8"
    )
    _render_pdf(out_dir / "report.pdf", result, site, load)

    with (out_dir / "candidates.csv").open("w", newline="", encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["tariff", "eligible", "reason", "annual_aud"])
        for c in result.candidates:
            w.writerow([c.code, c.eligible, c.reason, c.annual_aud])

    selection = {
        "result": asdict(result),
        "site": site.model_dump(),
        "load": {
            "source_path": load.attrs.get("source_path"),
            "source_type": load.attrs.get("source_type"),
            "nmi": load.attrs.get("nmi"),
            "start": str(pd.Timestamp(load.index[0])),
            "end": str(pd.Timestamp(load.index[-1])),
            "annual_mwh": result.load_summary.annual_mwh,
        },
        "generated_at": _dt.datetime.now().isoformat(timespec="seconds"),
    }
    (out_dir / "selection.json").write_text(
        json.dumps(selection, indent=2, default=str), encoding="utf-8"
    )
    return {
        "html": str(out_dir / "report.html"),
        "pdf": str(out_dir / "report.pdf"),
        "csv": str(out_dir / "candidates.csv"),
        "json": str(out_dir / "selection.json"),
    }


def export_tariff_batch_summary(out_dir: Path, rows: list[dict]) -> None:
    """Cross-project summary for a batch tariff job.

    ``rows``: ``{"project", "ok", ...asdict(TariffSelectionResult)}`` or
    ``{"project", "ok": False, "error"}``.
    """
    out_dir = Path(out_dir)
    generated = _dt.datetime.now().strftime("%Y-%m-%d %H:%M")

    def _cost(r: dict) -> Optional[float]:
        return next(
            (c["annual_aud"] for c in r.get("candidates", [])
             if c["code"] == r.get("chosen") and c["annual_aud"] is not None),
            None,
        )

    body = []
    for r in rows:
        name = html.escape(r["project"])
        link = f"<a href='{name}/report.html'>{name}</a>"
        if not r.get("ok"):
            body.append(
                f"<tr><td>{link}</td><td colspan='4' class='bad'>"
                f"FAILED: {html.escape(r.get('error', ''))}</td></tr>"
            )
            continue
        ls = r.get("load_summary", {})
        cost = _cost(r)
        body.append(
            f"<tr><td>{link}</td><td>{html.escape(r.get('chosen') or '—')}</td>"
            f"<td class='num'>{f'${cost:,.0f}' if cost is not None else '—'}</td>"
            f"<td class='num'>{ls.get('annual_mwh', 0):,.1f}</td>"
            f"<td class='num'>{ls.get('peak_kva', 0):,.0f}</td></tr>"
        )
    html_doc = f"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<title>Batch tariff selection summary</title>
{_HTML_STYLE}
<style>td.num {{ text-align: right; }} td.bad {{ color: var(--bad); }}</style>
</head>
<body>
<header>
  <h1>Batch tariff selection summary</h1>
  <div class="meta">{len(rows)} project(s) &middot; generated {generated}</div>
</header>
<div class="container">
  <table><thead><tr><th>Project</th><th>Chosen tariff</th>
  <th>Annual $ (AUD)</th><th>Annual MWh</th><th>Peak kVA</th></tr></thead>
  <tbody>{''.join(body)}</tbody></table>
</div>
</body>
</html>
"""
    (out_dir / "summary.html").write_text(html_doc, encoding="utf-8")

    from reportlab.lib import colors
    from reportlab.lib.pagesizes import A4
    from reportlab.lib.styles import getSampleStyleSheet
    from reportlab.lib.units import mm
    from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle

    styles = getSampleStyleSheet()
    doc = SimpleDocTemplate(
        str(out_dir / "summary.pdf"), pagesize=A4,
        leftMargin=18 * mm, rightMargin=18 * mm,
        topMargin=16 * mm, bottomMargin=16 * mm,
        title="Batch tariff selection summary",
    )
    data = [["Project", "Chosen", "Annual $ (AUD)", "Annual MWh", "Peak kVA"]]
    for r in rows:
        if not r.get("ok"):
            data.append([r["project"], "FAILED", r.get("error", "")[:60], "", ""])
            continue
        ls = r.get("load_summary", {})
        cost = _cost(r)
        data.append([
            r["project"], r.get("chosen") or "—",
            f"${cost:,.0f}" if cost is not None else "—",
            f"{ls.get('annual_mwh', 0):,.1f}", f"{ls.get('peak_kva', 0):,.0f}",
        ])
    t = Table(data, repeatRows=1)
    t.setStyle(TableStyle([
        ("BACKGROUND", (0, 0), (-1, 0), colors.HexColor("#1e3a8a")),
        ("TEXTCOLOR", (0, 0), (-1, 0), colors.white),
        ("FONTSIZE", (0, 0), (-1, -1), 8),
        ("GRID", (0, 0), (-1, -1), 0.4, colors.HexColor("#cbd5e1")),
        ("ALIGN", (2, 1), (-1, -1), "RIGHT"),
    ]))
    doc.build([
        Paragraph("Batch tariff selection summary", styles["Title"]),
        Spacer(1, 4 * mm),
        t,
    ])
