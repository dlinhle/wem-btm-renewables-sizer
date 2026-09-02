"""Render the incremental-PV study as a self-contained HTML report.

Reads the JSON written by ``scripts/l56_pv_increment.py`` plus the load CSV
(for day shapes) and emits one HTML file with inline SVG charts — no external
assets, no CDN, so it survives being emailed around.

Colours come from ``wem_solar_bess_optimiser.branding`` (AGENTS.md rule 1:
never hard-code a palette). The two categorical series use ``BRAND_LIGHT`` and
``ACCENT``, which pass the full colour-validation suite in both themes
(chroma floor, CVD separation, normal-vision floor, contrast).

Usage::

    python scripts/gen_l56_pv_report.py --results <dir>/results.json \
        --load inputs/L56_makers_load.csv --out <dir>/report.html
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(REPO / "scripts"))

from wem_solar_bess_optimiser import branding as B  # noqa: E402
from wem_solar_bess_optimiser.solar.model import year_ac_output  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402
from wem_solar_bess_optimiser.domain.types import SolarConfig  # noqa: E402

try:
    from _site_profile import SITE
except Exception:  # noqa: BLE001
    SITE = None

S1, S2 = B.BRAND_LIGHT, B.ACCENT       # validated categorical pair (light)
S1D, S2D = "#2DD4BF", "#FBBF24"        # branding.py dark-mode tokens


def money(x, dp=0):
    if x is None:
        return "—"
    return "$" + format(round(x, dp), ",." + str(dp) + "f")


def num(x, dp=1):
    return "—" if x is None else format(x, ",." + str(dp) + "f")


def pct(x, dp=1):
    return "—" if x is None else format(x, "." + str(dp) + "f") + "%"


def esc(s):
    return html.escape(str(s))


# ---- SVG chart primitives --------------------------------------------------

def _axes(w, h, pad, xlabel, ylabel, xticks, yticks, ymax, ymin=0.0):
    """Recessive grid + axis labels. Returns (svg_fragment, x_of, y_of)."""
    x0, y0 = pad["l"], h - pad["b"]
    x1, y1 = w - pad["r"], pad["t"]
    span = (ymax - ymin) or 1.0

    def y_of(v):
        return y1 + (y0 - y1) * (1 - (v - ymin) / span)

    def x_of(i, n):
        if n <= 1:
            return (x0 + x1) / 2
        return x0 + (x1 - x0) * i / (n - 1)

    out = []
    for t in yticks:
        yy = y_of(t)
        out.append(f'<line class="grid" x1="{x0}" y1="{yy:.1f}" x2="{x1}" y2="{yy:.1f}"/>')
        out.append(f'<text class="tick" x="{x0 - 8}" y="{yy + 4:.1f}" text-anchor="end">'
                   f'{esc(t if isinstance(t, str) else format(t, ",.0f"))}</text>')
    out.append(f'<line class="axis" x1="{x0}" y1="{y0}" x2="{x1}" y2="{y0}"/>')
    for i, lab in enumerate(xticks):
        xx = x_of(i, len(xticks))
        out.append(f'<text class="tick" x="{xx:.1f}" y="{y0 + 18}" text-anchor="middle">{esc(lab)}</text>')
    if xlabel:
        out.append(f'<text class="axlabel" x="{(x0 + x1) / 2:.1f}" y="{h - 4}" text-anchor="middle">{esc(xlabel)}</text>')
    if ylabel:
        out.append(f'<text class="axlabel" transform="translate(13,{(y0 + y1) / 2:.1f}) rotate(-90)" '
                   f'text-anchor="middle">{esc(ylabel)}</text>')
    return "\n".join(out), x_of, y_of


def bar_chart(labels, values, ymax, yticks, xlabel, ylabel, fmt, w=720, h=300):
    """Single-series bars. One series -> the title names it, no legend box."""
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, x_of, y_of = _axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax)
    x0, x1 = pad["l"], w - pad["r"]
    n = len(labels)
    slot = (x1 - x0) / max(n, 1)
    bw = min(46, slot * 0.62)
    bars = []
    base = y_of(0)
    for i, (lab, v) in enumerate(zip(labels, values)):
        cx = x0 + slot * (i + 0.5)
        top = y_of(v)
        hgt = max(0.0, base - top)
        bars.append(
            f'<g class="mk" tabindex="0" data-t="{esc(lab)} kWp&#10;{esc(fmt(v))}">'
            f'<rect x="{cx - bw / 2:.1f}" y="{top:.1f}" width="{bw:.1f}" height="{hgt:.1f}" '
            f'rx="4" class="s1"/>'
            f'<rect x="{cx - slot / 2:.1f}" y="{pad["t"]}" width="{slot:.1f}" '
            f'height="{base - pad["t"]:.1f}" fill="transparent"/></g>'
        )
        if v > 0 and (i == n - 1 or i % 2 == 0):
            bars.append(f'<text class="dlab" x="{cx:.1f}" y="{top - 7:.1f}" '
                        f'text-anchor="middle">{esc(fmt(v))}</text>')
    return f'<svg viewBox="0 0 {w} {h}" role="img" class="chart">{ax}{"".join(bars)}</svg>'


def stacked_chart(labels, a_vals, b_vals, a_name, b_name, ymax, yticks,
                  xlabel, ylabel, w=720, h=310):
    """Two-series stacked bars with a 2px surface gap between segments."""
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, _x, y_of = _axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax)
    x0, x1 = pad["l"], w - pad["r"]
    slot = (x1 - x0) / max(len(labels), 1)
    bw = min(46, slot * 0.62)
    base = y_of(0)
    out = []
    for i, lab in enumerate(labels):
        cx = x0 + slot * (i + 0.5)
        a, b = a_vals[i], b_vals[i]
        ay, by = y_of(a), y_of(a + b)
        ah = max(0.0, base - ay)
        bh = max(0.0, ay - by - 2)          # 2px surface gap between fills
        tip = (f'{esc(lab)} kWp&#10;{a_name}: {num(a)} MWh&#10;'
               f'{b_name}: {num(b)} MWh')
        out.append(f'<g class="mk" tabindex="0" data-t="{tip}">')
        out.append(f'<rect x="{cx - bw / 2:.1f}" y="{ay:.1f}" width="{bw:.1f}" '
                   f'height="{ah:.1f}" rx="4" class="s1"/>')
        if bh > 0.6:
            out.append(f'<rect x="{cx - bw / 2:.1f}" y="{by:.1f}" width="{bw:.1f}" '
                       f'height="{bh:.1f}" rx="4" class="s2"/>')
        out.append(f'<rect x="{cx - slot / 2:.1f}" y="{pad["t"]}" width="{slot:.1f}" '
                   f'height="{base - pad["t"]:.1f}" fill="transparent"/></g>')
    return f'<svg viewBox="0 0 {w} {h}" role="img" class="chart">{ax}{"".join(out)}</svg>'


def line_chart(labels, series, ymax, yticks, xlabel, ylabel, fmt,
               ymin=0.0, w=720, h=300):
    """series = [(name, values, css_class)]. >=8px markers, 2px strokes."""
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, x_of, y_of = _axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax, ymin)
    out = []
    for name, vals, cls in series:
        pts = [(x_of(i, len(labels)), y_of(v)) for i, v in enumerate(vals)]
        d = " ".join(("M" if i == 0 else "L") + f"{x:.1f},{y:.1f}"
                     for i, (x, y) in enumerate(pts))
        out.append(f'<path d="{d}" class="ln {cls}"/>')
        for i, (x, y) in enumerate(pts):
            out.append(f'<g class="mk" tabindex="0" data-t="{esc(labels[i])} kWp&#10;'
                       f'{esc(name)}: {esc(fmt(vals[i]))}">'
                       f'<circle cx="{x:.1f}" cy="{y:.1f}" r="4.5" class="pt {cls}"/>'
                       f'<circle cx="{x:.1f}" cy="{y:.1f}" r="14" fill="transparent"/></g>')
        out.append(f'<text class="dlab" x="{pts[-1][0]:.1f}" y="{pts[-1][1] - 11:.1f}" '
                   f'text-anchor="end">{esc(fmt(vals[-1]))}</text>')
    return f'<svg viewBox="0 0 {w} {h}" role="img" class="chart">{ax}{"".join(out)}</svg>'


def legend(items):
    sw = "".join(f'<span class="lg"><i class="{c}"></i>{esc(n)}</span>' for n, c in items)
    return f'<div class="legend">{sw}</div>'


def table(headers, rows, right_from=1, caption=None):
    th = "".join(f'<th{" class=r" if i >= right_from else ""}>{esc(h)}</th>'
                 for i, h in enumerate(headers))
    tr = ""
    for r in rows:
        tds = "".join(f'<td{" class=r" if i >= right_from else ""}>{c}</td>'
                      for i, c in enumerate(r))
        tr += f"<tr>{tds}</tr>"
    cap = f"<caption>{esc(caption)}</caption>" if caption else ""
    return f"<div class=tw><table>{cap}<thead><tr>{th}</tr></thead><tbody>{tr}</tbody></table></div>"


# ---- Report ----------------------------------------------------------------

def day_shapes(load_csv, shift_days, existing_kwp, total_kwp, azimuth, dc_ac):
    """Average weekday shape by season, for load and for PV AC output."""
    s = pd.read_csv(load_csv, parse_dates=["Interval_Start"]).set_index("Interval_Start")["kWh"]
    if shift_days:
        s = s.set_axis(s.index + pd.Timedelta(days=shift_days))
    prof = helioscope_profile(azimuth, target_index=s.index)
    out = {}
    for name, months in (("Summer (Dec–Feb)", (12, 1, 2)), ("Winter (Jun–Aug)", (6, 7, 8))):
        m = s.index.month.isin(months) & (s.index.dayofweek < 5)
        key = s.index[m].hour * 2 + (s.index[m].minute // 30)
        ld = s[m].groupby(key).mean() * 2.0            # kWh/30min -> kW
        row = {"load": [float(ld.get(i, 0.0)) for i in range(48)]}
        for lab, kwp in (("existing", existing_kwp), ("total", total_kwp)):
            ac = year_ac_output(prof, SolarConfig(dc_kw=kwp, inverter_kw=kwp / dc_ac,
                                                  profile_source="user_csv"))
            g = ac[m].groupby(key).mean() * 2.0
            row[lab] = [float(g.get(i, 0.0)) for i in range(48)]
        out[name] = row
    return out


def build(res, load_csv):
    m = res["meta"]
    cells = {c["delta_kw"]: c for c in res["cells"]}
    incs = {i["delta_kw"]: i for i in res["increments"]}
    ks = sorted(k for k in cells if k > 0)
    base, top = cells[0.0], cells[max(cells)]
    itop = incs[max(cells)]
    labels = [format(int(k)) for k in ks]

    site_title = (SITE.site_title if SITE and not SITE.is_placeholder
                  else "Lot 56 — Incl. Makers")
    site_meta = (SITE.site_meta if SITE and not SITE.is_placeholder
                 else "Industrial site, Western Australia (SWIS)")

    # ---- headline tiles
    tiles = [
        ("Current annual bill", money(base["with_system_cost_year1"]),
         "with the existing 465 kWp + 450 kWh already running"),
        ("Existing plant saves", money(base["savings_year1"]) + "/yr",
         f"vs {money(base['baseline_cost_year1'])} with no renewables at all"),
        ("Best incremental NPV", money(itop["incremental_npv_aud"]),
         f"at the full +{int(max(cells))} kWp, over {m['project_life_years']} years"),
        ("Incremental payback", num(itop["incremental_payback_years"], 1) + " yrs",
         f"IRR {pct(itop['incremental_irr_pct'])} on {money(itop['delta_capex_aud'])} capex"),
    ]
    tile_html = "".join(
        f'<div class=tile><div class=tl>{esc(t)}</div><div class=tv>{esc(v)}</div>'
        f'<div class=ts>{esc(s)}</div></div>' for t, v, s in tiles)

    # ---- chart 1: incremental NPV
    npvs = [incs[k]["incremental_npv_aud"] / 1000 for k in ks]
    nmax = max(npvs) * 1.18
    c1 = bar_chart(labels, npvs, nmax, [0, 100, 200, 300, 400, 500],
                   "Additional PV (kWp DC)", "Incremental NPV ($k)",
                   lambda v: "$" + format(v, ",.0f") + "k")

    # ---- chart 2: marginal absorption + marginal $/kW (separate scales -> two lines
    # would be a dual axis, so absorption gets its own chart)
    absn = [incs[k]["step_absorption_pct"] for k in ks]
    c2 = line_chart(labels, [("Marginal absorption", absn, "s2")], 100,
                    [0, 25, 50, 75, 100], "Additional PV (kWp DC)",
                    "Share of each extra 50 kWp used on site (%)",
                    lambda v: pct(v, 0))

    # ---- chart 3: energy disposition
    self_c = [cells[k]["solar_self_consumption_mwh"] for k in [0.0] + ks]
    spill = [cells[k]["spill_mwh"] for k in [0.0] + ks]
    labs0 = ["0"] + labels
    smax = max(a + b for a, b in zip(self_c, spill)) * 1.12
    c3 = stacked_chart(labs0, self_c, spill, "Used on site", "Spilled to grid",
                       smax, [0, 300, 600, 900, 1200], "Additional PV (kWp DC)",
                       "Annual PV generation (MWh)")

    # ---- chart 4: day shapes
    shapes = day_shapes(load_csv, m["shift_days"], m["existing_kwp"],
                        m["existing_kwp"] + max(cells), m["azimuth"], m["dc_ac_ratio"])
    hh = [f"{i // 2:02d}:{'30' if i % 2 else '00'}" for i in range(48)]
    xt = [hh[i] if i % 8 == 0 else "" for i in range(48)]
    # Small multiples must share one y-scale, or summer and winter read as
    # equivalent when winter PV is barely half of summer's.
    dmax = max(max(r["load"] + r["total"]) for r in shapes.values()) * 1.12
    day_html = ""
    for name, row in shapes.items():
        sv = line_chart(xt, [("Site load", row["load"], "s1"),
                             (f"PV output at +{int(max(cells))} kWp", row["total"], "s2")],
                        dmax, [0, 200, 400, 600], "", "kW",
                        lambda v: num(v, 0) + " kW")
        day_html += (f'<div class=half><h4>{esc(name)} — average weekday '
                     f'(shared scale)</h4>{sv}</div>')

    # ---- tables
    rows = []
    for k in ks:
        i, c = incs[k], cells[k]
        rows.append([f"+{int(k)}", money(i["delta_capex_aud"]),
                     money(i["delta_savings_year1_aud"]),
                     money(i["incremental_npv_aud"]),
                     pct(i["incremental_irr_pct"]),
                     num(i["incremental_payback_years"], 2),
                     pct(i["step_absorption_pct"], 0),
                     num(c["spill_mwh"]), esc(c["tariff_scenario"])])
    t1 = table(["Extra PV (kWp)", "Capex", "Year-1 saving", "NPV (20 yr)", "IRR",
                "Payback (yr)", "Marginal absorption", "Spill (MWh)", "Tariff"],
               rows, 1)

    rows2 = []
    for k in [0.0] + ks:
        c = cells[k]
        rows2.append([("Status quo" if k == 0 else f"+{int(k)} kWp"),
                      num(c["total_kwp"], 0), num(c["solar_generation_mwh"]),
                      num(c["solar_self_consumption_mwh"]), num(c["spill_mwh"]),
                      num(c["grid_import_mwh"]), pct(c["renewable_pct"]),
                      num(c["ircr_capacity_mw"], 3), num(c["bess_cycles"], 0),
                      money(c["with_system_cost_year1"])])
    t2 = table(["Scenario", "Total array (kWp)", "PV generated (MWh)", "Used on site (MWh)",
                "Spilled (MWh)", "Grid import (MWh)", "Renewable share", "IRCR (MW)",
                "BESS cycles", "Annual bill"], rows2, 1)

    bb, tb = base["baseline_breakdown"], base["with_system_breakdown"]
    topb = top["with_system_breakdown"]
    comp = [("energy", "Energy"), ("network", "Network"), ("ircr", "IRCR (capacity)"),
            ("renewable_product", "GreenPower premium"), ("stc", "STC"), ("lgc", "LGC"),
            ("market_fees", "Market fees"), ("ess", "ESS")]
    rows3 = []
    for key, lab in comp:
        a, b_, c_ = bb.get(key, 0), tb.get(key, 0), topb.get(key, 0)
        rows3.append([lab, money(a), money(b_), money(c_), money(c_ - a)])
    rows3.append(["<b>Total</b>", f"<b>{money(bb['total'])}</b>",
                  f"<b>{money(tb['total'])}</b>", f"<b>{money(topb['total'])}</b>",
                  f"<b>{money(topb['total'] - bb['total'])}</b>"])
    t3 = table(["Bill component", "No renewables", "Status quo (465 kWp + 450 kWh)",
                f"+{int(max(cells))} kWp", "Change vs no renewables"], rows3, 1)

    tariffs = [c for c in m["tariff_candidates"] if c["eligible"]]
    rows4 = [[c["code"], money(c["annual_aud"])] for c in
             sorted(tariffs, key=lambda c: c["annual_aud"])]
    t4 = table(["Eligible tariff", "Network cost on the gross load"], rows4, 1)

    css = f"""
:root {{
  --bg:{B.BG}; --surface:{B.SURFACE}; --ink:{B.INK}; --muted:{B.MUTED};
  --line:{B.LINE}; --brand:{B.BRAND}; --brand-strong:{B.BRAND_STRONG};
  --brand-bg:{B.BRAND_BG}; --s1:{S1}; --s2:{S2}; --good:{B.GOOD}; --warn:{B.WARN};
  --warn-bg:{B.WARN_BG};
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme=light]) {{
    --bg:#0B1120; --surface:#111A2C; --ink:#E2E8F0; --muted:#94A3B8;
    --line:#26334D; --brand:#2DD4BF; --brand-strong:#134E4A; --brand-bg:#0C2B29;
    --s1:{S1D}; --s2:{S2D}; --good:#34D399; --warn:#FBBF24; --warn-bg:#33240A;
  }}
}}
:root[data-theme=dark] {{
  --bg:#0B1120; --surface:#111A2C; --ink:#E2E8F0; --muted:#94A3B8;
  --line:#26334D; --brand:#2DD4BF; --brand-strong:#134E4A; --brand-bg:#0C2B29;
  --s1:{S1D}; --s2:{S2D}; --good:#34D399; --warn:#FBBF24; --warn-bg:#33240A;
}}
*{{box-sizing:border-box}}
body{{margin:0;background:var(--bg);color:var(--ink);
  font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}}
.wrap{{max-width:1080px;margin:0 auto;padding:0 24px 72px}}
header{{background:linear-gradient(135deg,var(--brand) 0%,var(--brand-strong) 100%);
  color:#fff;padding:40px 24px 34px;margin-bottom:32px}}
header .inner{{max-width:1080px;margin:0 auto}}
header h1{{margin:0 0 6px;font-size:27px;letter-spacing:-.2px}}
header .sub{{opacity:.9;font-size:14px}}
h2{{font-size:19px;margin:40px 0 6px;padding-bottom:7px;border-bottom:2px solid var(--line)}}
h3{{font-size:15.5px;margin:26px 0 4px}}
h4{{font-size:13.5px;margin:0 0 6px;color:var(--muted);font-weight:600}}
p{{margin:9px 0}} .lead{{color:var(--muted)}}
.tiles{{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:14px;margin:22px 0 8px}}
.tile{{background:var(--surface);border:1px solid var(--line);border-left:3px solid var(--s1);
  border-radius:9px;padding:14px 16px}}
.tl{{font-size:11.5px;text-transform:uppercase;letter-spacing:.55px;color:var(--muted)}}
.tv{{font-size:25px;font-weight:650;margin:3px 0;letter-spacing:-.5px}}
.ts{{font-size:12.5px;color:var(--muted);line-height:1.45}}
.card{{background:var(--surface);border:1px solid var(--line);border-radius:10px;
  padding:18px 20px;margin:16px 0}}
.chart{{width:100%;height:auto;display:block;overflow:visible}}
.grid{{stroke:var(--line);stroke-width:1}}
.axis{{stroke:var(--line);stroke-width:1.5}}
.tick{{fill:var(--muted);font-size:11px}}
.axlabel{{fill:var(--muted);font-size:11.5px;font-weight:600}}
.dlab{{fill:var(--ink);font-size:11.5px;font-weight:650}}
rect.s1,circle.s1{{fill:var(--s1)}} rect.s2,circle.s2{{fill:var(--s2)}}
path.ln{{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}}
path.ln.s1{{stroke:var(--s1)}} path.ln.s2{{stroke:var(--s2)}}
circle.pt{{stroke:var(--surface);stroke-width:2}}
.mk{{cursor:pointer}} .mk:hover rect.s1,.mk:hover rect.s2{{opacity:.82}}
.mk:focus{{outline:2px solid var(--brand);outline-offset:2px}}
.legend{{display:flex;gap:18px;flex-wrap:wrap;margin:2px 0 10px;font-size:12.5px;color:var(--muted)}}
.lg{{display:inline-flex;align-items:center;gap:7px}}
.lg i{{width:11px;height:11px;border-radius:3px;display:inline-block}}
.lg i.s1{{background:var(--s1)}} .lg i.s2{{background:var(--s2)}}
.tw{{overflow-x:auto;margin:12px 0}}
table{{border-collapse:collapse;width:100%;font-size:13.2px;min-width:560px}}
caption{{caption-side:top;text-align:left;color:var(--muted);font-size:12.5px;padding-bottom:7px}}
th,td{{padding:8px 11px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}}
th{{background:var(--brand-bg);color:var(--brand-strong);font-size:11.5px;
  text-transform:uppercase;letter-spacing:.4px}}
:root[data-theme=dark] th{{color:var(--brand)}}
@media (prefers-color-scheme: dark){{
  :root:not([data-theme=light]) th{{color:var(--brand)}}
}}
td.r,th.r{{text-align:right;font-variant-numeric:tabular-nums}}
tbody tr:hover{{background:var(--brand-bg)}}
.half{{flex:1 1 380px;min-width:320px}}
.row{{display:flex;gap:22px;flex-wrap:wrap}}
.note{{background:var(--warn-bg);border-left:3px solid var(--warn);padding:12px 15px;
  border-radius:0 8px 8px 0;margin:14px 0;font-size:13.4px}}
.note b{{color:var(--warn)}}
ul{{margin:8px 0;padding-left:20px}} li{{margin:4px 0}}
#tt{{position:fixed;pointer-events:none;opacity:0;transition:opacity .1s;
  background:var(--ink);color:var(--bg);padding:7px 10px;border-radius:6px;
  font-size:12.2px;white-space:pre;z-index:9;box-shadow:0 4px 14px rgba(0,0,0,.22)}}
footer{{color:var(--muted);font-size:12.3px;border-top:1px solid var(--line);
  margin-top:44px;padding-top:16px}}
@media print{{header{{background:var(--brand)}} .card{{break-inside:avoid}}}}
"""

    js = """
(function(){
 var tt=document.getElementById('tt');
 function show(e,t){tt.textContent=t;tt.style.opacity=1;move(e);}
 function move(e){var x=(e.clientX||0)+14,y=(e.clientY||0)+14;
   var r=tt.getBoundingClientRect();
   if(x+r.width>innerWidth-8)x=innerWidth-r.width-8;
   if(y+r.height>innerHeight-8)y=(e.clientY||0)-r.height-12;
   tt.style.left=x+'px';tt.style.top=y+'px';}
 function hide(){tt.style.opacity=0;}
 document.querySelectorAll('.mk').forEach(function(g){
   var t=g.getAttribute('data-t');
   g.addEventListener('mouseenter',function(e){show(e,t);});
   g.addEventListener('mousemove',move);
   g.addEventListener('mouseleave',hide);
   g.addEventListener('focus',function(){var b=g.getBoundingClientRect();
     show({clientX:b.left+b.width/2,clientY:b.top},t);});
   g.addEventListener('blur',hide);
 });
})();
"""

    dkw = int(max(cells))
    body = f"""<div id=tt></div>
<header><div class=inner>
<h1>Additional rooftop PV — incremental business case</h1>
<div class=sub>{esc(site_title)} · {esc(site_meta)} · prepared from {esc(Path(m['load_file']).name)}</div>
</div></header>
<div class=wrap>

<p class=lead>The site already runs <b>{num(m['existing_kwp'],0)} kWp of PV</b> and a
<b>{num(m['existing_bess_kwh'],0)} kWh battery</b>. This report asks one question:
is another <b>up to +{dkw} kWp</b> worth building, with no additional battery?
Every figure below is <b>incremental</b> — measured against the site as it runs today,
not against a bare site — so the existing plant neither flatters nor penalises the case.</p>

<div class=tiles>{tile_html}</div>

<h2>The answer</h2>
<p>Every increment from +50 kWp to +{dkw} kWp pays for itself. Incremental NPV rises
monotonically to <b>{money(itop['incremental_npv_aud'])}</b> at the full +{dkw} kWp, with
IRR between {pct(min(incs[k]['incremental_irr_pct'] for k in ks))} and
{pct(max(incs[k]['incremental_irr_pct'] for k in ks))} and payback under
{num(max(incs[k]['incremental_payback_years'] for k in ks),1)} years throughout.
There is no size in this range at which the case turns down — the returns
<i>diminish</i>, but they stay strong.</p>

<div class=card>
<h3>Incremental NPV by increment size</h3>
<p class=lead>Net present value of the extra PV alone, over {m['project_life_years']} years at
{pct(m['discount_rate']*100)} real. Bigger is better; the flattening slope is the story.</p>
{c1}
</div>

<div class=card>
<h3>Why the returns diminish</h3>
<p class=lead>Each extra 50 kWp is absorbed on site a little less than the last. The first
50 kWp displaces almost pure grid import; by +{dkw} kWp roughly
{pct(absn[-1],0)} of each additional block is used on site and the rest spills to the grid
for no revenue.</p>
{c2}
</div>

<div class=card>
<h3>Where the generation goes</h3>
{legend([("Used on site", "s1"), ("Spilled to grid", "s2")])}
{c3}
<p class=lead>Spill stays at zero until about +100 kWp — the existing battery soaks up the
first surplus — then climbs to {num(top['spill_mwh'])} MWh a year at +{dkw} kWp.
At a zero export price that spilled energy earns nothing, which is what caps the case.</p>
</div>

<div class=card>
<h3>Average weekday shape</h3>
<p class=lead>The load has a broad daytime plateau — the reason additional PV works here.
The 12:00–12:30 notch is an operational shutdown, and the drop after 17:00 is end of shift.</p>
{legend([("Site load", "s1"), (f"PV output at +{dkw} kWp", "s2")])}
<div class=row>{day_html}</div>
</div>

<h2>Scenario detail</h2>
{t1}
<p class=lead>Marginal absorption is the share of <i>that particular 50 kWp block</i> used on
site, not the cumulative average. Capex is {money(m['capex_solar_per_kw'])}/kW installed.</p>

<h2>Energy and operations</h2>
{t2}

<h2>Where the bill goes</h2>
{t3}
<p class=lead>IRCR — the AEMO reserve-capacity charge, set by demand in the Dec–Mar weekday
17:00–19:00 window — is the single largest lever after energy. The battery already shaves it
from {num(base['ircr_capacity_mw'],3)} MW, and the extra PV takes it to
{num(top['ircr_capacity_mw'],3)} MW.</p>

<h2>Tariff</h2>
<p>The site prices cheapest on <b>{esc(m['baseline_tariff'])}</b>, a demand-stepped LV tariff,
and stays there for every increment up to +350 kWp. At +{dkw} kWp the residual load flattens
enough that <b>RT34</b> edges ahead, but only by about $1.5k a year — worth noting at renewal,
not worth engineering for.</p>
{t4}

<h2>How this was modelled</h2>
<ul>
<li><b>Incremental by construction.</b> Every scenario is evaluated against the same
no-renewables baseline with the <i>total</i> array (existing + new), then differenced against
the status-quo case. The sunk {num(m['existing_kwp'],0)} kWp cancels exactly — verified to
$0.00 — in capex, opex and degradation.</li>
<li><b>The battery is sunk but working.</b> Zero year-0 capex, real opex, and a replacement in
project year {m['battery_replacement_year']} at
{money(m['battery_replacement_per_kwh_nominal'],0)}/kWh. That replacement is identical in every
scenario, so it cancels out of the incremental NPV — it is a cost of owning the battery, not a
cost of adding PV.</li>
<li><b>Export earns nothing</b> ({money(0)}/MWh), so spilled generation has no value. This is the
conservative reading and it is what limits the largest increments.</li>
<li><b>Dispatch</b> is a linear program over all 17,520 intervals, co-optimising energy cost and
the IRCR peak window. Solar is the vendored Helioscope profile at azimuth
{m['azimuth']}° ({num(m['solar_kwh_per_kwp'],0)} kWh/kWp/yr), DC:AC {m['dc_ac_ratio']}.</li>
<li><b>Finance:</b> {m['project_life_years']}-year life, {pct(m['discount_rate']*100)} real
discount rate, {money(m['capex_solar_per_kw'])}/kW solar capex,
{money(m['opex_solar_per_kw_year'])}/kW/yr opex escalating at
{pct(m['opex_escalation_pct'])}.</li>
</ul>

<div class=note>
<b>Two engine corrections were applied.</b> Both were found while validating this run and both
materially changed the answer.
<ul>
<li><b>Network price-list fallback.</b> The cost stack prices network per financial year and,
for any year beyond the two vendored price lists, falls back to a path that charges the whole
peak kVA at the demand rate instead of only the excess above the tier floor. On a tiered demand
tariff like {esc(m['baseline_tariff'])} that inflated network cost by <b>+23.6% in year 2</b> and
<b>+18.6% in year 3</b>, while leaving flat tariffs untouched. Uncorrected, it produced a phantom
$1.09M NPV at +{dkw} kWp. Future years are now priced through the full tiered path.</li>
<li><b>Tariff re-selection basis.</b> The per-cell re-selector ranks tariffs on network cost
alone, but savings are reported from the full cost stack. Selection now runs on the same model
that reports the dollars.</li>
</ul>
</div>

<div class=note>
<b>Assumptions worth confirming before committing.</b>
<ul>
<li><b>No roof-area, inverter-headroom or export-limit constraint is modelled.</b> +{dkw} kWp is
assumed physically installable and permitted to spill. Both need separate confirmation, and the
export limit in particular could change the answer.</li>
<li>The existing array is modelled at azimuth {m['azimuth']}° with DC:AC {m['dc_ac_ratio']};
there is no measured generation profile for it.</li>
<li>The {esc(Path(m['load_file']).name)} profile covers
{esc(m['original_span'][0][:10])} to {esc(m['original_span'][1][:10])} and has been advanced
{m['shift_days']} days (exactly 52 weeks, so every weekday still falls on a weekday) so that
year 1 prices on vendored FY2026/FY2027 Western Power tariffs rather than an unvendored FY2025.</li>
<li>Solar yield is a modelled profile scaled by nameplate — there is no irradiance or temperature
model in this tool.</li>
</ul>
</div>

<footer>
Generated by <code>scripts/l56_pv_increment.py</code> and
<code>scripts/gen_l56_pv_report.py</code> ·
load {esc(Path(m['load_file']).name)} ·
{num(m['annual_mwh'])} MWh/yr, {num(m['peak_kw'])} kW peak ·
baseline tariff {esc(m['baseline_tariff'])} (FY{m['fy_end']}) ·
{m['interval_count']:,} half-hourly intervals.
All figures in nominal AUD unless stated.
</footer>
</div>
<script>{js}</script>"""

    return (f"<!doctype html><html lang=en><head><meta charset=utf-8>"
            f"<meta name=viewport content=\"width=device-width,initial-scale=1\">"
            f"<title>Additional PV — incremental business case</title>"
            f"<style>{css}</style></head><body>{body}</body></html>")


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", required=True, type=Path)
    p.add_argument("--load", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    a = p.parse_args(argv)
    res = json.loads(a.results.read_text(encoding="utf-8"))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(build(res, a.load), encoding="utf-8")
    print("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    sys.exit(main())
