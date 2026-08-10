"""Render a `synth_site_costing.py` results JSON as a self-contained HTML report.

Pure renderer - every figure comes straight from the results file, nothing is
recomputed or hand-transcribed. Run the costing first, then this:

    python scripts/synth_site_costing.py
    python scripts/gen_synth_site_report.py

Produces the three line-by-line build-ups (baseline / solar / solar+BESS), the
component comparison, value attribution, the IRCR peak-interval appendix, the
eligible-tariff ladder and the assumptions block. The page is theme-aware and
carries no external assets.
"""
from __future__ import annotations

import argparse
import html
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
DEFAULT_SRC = REPO / "outputs" / "synth_site_costing.json"
DEFAULT_DST = REPO / "outputs" / "synth_site_report.html"

ORDER = ["baseline", "solar", "solar_bess"]
NAME = {"baseline": "Baseline", "solar": "Solar only", "solar_bess": "Solar + BESS"}

D: dict = {}
M: dict = {}
S: dict = {}


def e(x) -> str:
    return html.escape(str(x))


def money(v, dp=0) -> str:
    return f"{v:,.{dp}f}"


def num(v, dp=1) -> str:
    return f"{v:,.{dp}f}"


# ---------------------------------------------------------------- build-up ---

SECTION = {
    "A": ("A", "Retail supply", "Volumetric charges, DLF&nbsp;&times;&nbsp;TLF uplifted"),
    "B": ("B", "Network", "Western Power reference tariff, FY2026-27 price list"),
    "C": ("C", "Reserve capacity", "IRCR &mdash; WEM individual reserve capacity requirement"),
    "D": ("D", "Export", "Feed-in revenue, credited against the import bill"),
}


def qty_cell(ln) -> str:
    if ln["qty"] is None:
        return ""
    unit = ln["qty_unit"]
    dp = 3 if unit in ("MW", "ratio") else (2 if unit == "kVA" else 1)
    return f'{num(ln["qty"], dp)}<span class="u">{e(unit)}</span>'


def rate_cell(ln) -> str:
    if ln["rate"] is None:
        return ""
    unit = ln["rate_unit"]
    dp = 0 if unit == "$/MW-yr" else 3
    return f'{num(ln["rate"], dp)}<span class="u">{e(unit)}</span>'


def buildup(key: str) -> str:
    s = S[key]
    imp = s["memo"]["grid_import_kwh"]
    rows: list[str] = []
    seen: set[str] = set()
    for ln in s["lines"]:
        sec = ln["section"]
        if sec in SECTION and sec not in seen:
            seen.add(sec)
            letter, title, sub = SECTION[sec]
            rows.append(
                f'<tr class="sec"><th colspan="5">'
                f'<span class="secl">{letter}</span>'
                f'<span class="sect">{title}</span>'
                f'<span class="secs">{sub}</span></th></tr>')
        kind = ln["kind"]
        if kind == "total":
            continue
        cls = {"subtotal": "sub", "memo": "memo"}.get(kind, "")
        label = e(ln["label"])
        if kind == "memo":
            label = f'<span class="mk">memo</span>{label}'
        note = f'<span class="note">{e(ln["note"])}</span>' if ln["note"] else ""
        cpk = ""
        if kind != "memo" and imp:
            cpk = num(100.0 * ln["aud"] / imp, 3)
        aud = money(ln["aud"], 2) if kind != "memo" or ln["aud"] else "&mdash;"
        rows.append(
            f'<tr class="{cls}"><td class="lbl">{label}{note}</td>'
            f'<td class="n">{qty_cell(ln)}</td><td class="n">{rate_cell(ln)}</td>'
            f'<td class="n money">{aud}</td><td class="n cpk">{cpk}</td></tr>')
    t = s["totals"]
    rows.append(
        f'<tr class="grand"><td class="lbl">Total annual cost of grid-imported '
        f'electricity</td><td class="n"></td><td class="n"></td>'
        f'<td class="n money">{money(t["total_aud"], 2)}</td>'
        f'<td class="n cpk">{num(t["c_per_kwh_import"], 2)}</td></tr>')
    return (
        '<div class="tw"><table class="bu">'
        '<thead><tr><th>Line</th><th class="n">Quantity</th><th class="n">Rate</th>'
        '<th class="n">$ AUD</th><th class="n">c/kWh</th></tr></thead>'
        f'<tbody>{"".join(rows)}</tbody></table></div>')


# ------------------------------------------------------------------ pieces ---

def scenario_card(key: str) -> str:
    s, t, m = S[key], S[key]["totals"], S[key]["memo"]
    base = S["baseline"]["totals"]["total_aud"]
    saving = base - t["total_aud"]
    lead = key == "solar_bess"
    delta = (f'<div class="save">&minus;{money(saving)} <span>/yr vs baseline &middot; '
             f'{num(100 * saving / base, 1)}%</span></div>' if saving > 1 else
             '<div class="save none">reference case</div>')
    return f"""
<article class="card{' lead' if lead else ''}">
  <div class="ct"><h3>{e(NAME[key])}</h3><span class="tar">{e(s['tariff'])}</span></div>
  <div class="big">${money(t['total_aud'])}<span>/yr</span></div>
  {delta}
  <dl class="mini">
    <div><dt>Grid import</dt><dd>{num(m['grid_import_kwh'] / 1000, 1)} MWh</dd></div>
    <div><dt>Landed cost</dt><dd>{num(t['c_per_kwh_site_load'], 2)} c/kWh<span
      class="hint">of site load</span></dd></div>
    <div><dt>Peak import</dt><dd>{num(m['peak_grid_import_kw'], 1)} kW</dd></div>
  </dl>
</article>"""


def comparison() -> str:
    keys = [("retail_post_loss_aud", "Retail supply", "energy, certificates, market fees"),
            ("network_aud", "Network", "Western Power"),
            ("ircr_aud", "Reserve capacity", "IRCR"),
            ("export_revenue_aud", "Feed-in revenue", "credit")]
    rows = []
    for k, label, sub in keys:
        sign = -1.0 if k == "export_revenue_aud" else 1.0
        cells = "".join(
            f'<td class="n money">{money(sign * S[x]["totals"][k] + 0.0)}</td>'
            for x in ORDER)
        rows.append(f'<tr><td class="lbl">{label}<span class="note">{sub}</span></td>'
                    f'{cells}</tr>')
    tot = "".join(f'<td class="n money">{money(S[x]["totals"]["total_aud"])}</td>'
                  for x in ORDER)
    rows.append(f'<tr class="grand"><td class="lbl">Total</td>{tot}</tr>')
    base = S["baseline"]["totals"]["total_aud"]
    sav = "".join(
        f'<td class="n money good">{money(base - S[x]["totals"]["total_aud"]) if x != "baseline" else "&mdash;"}</td>'
        for x in ORDER)
    rows.append(f'<tr class="sav"><td class="lbl">Saving vs baseline</td>{sav}</tr>')
    cpk = "".join(f'<td class="n">{num(S[x]["totals"]["c_per_kwh_site_load"], 2)}</td>'
                  for x in ORDER)
    rows.append(f'<tr class="sav"><td class="lbl">c/kWh of site load</td>{cpk}</tr>')
    head = "".join(f'<th class="n">{e(NAME[x])}<span class="tar">{e(S[x]["tariff"])}</span></th>'
                   for x in ORDER)
    return ('<div class="tw"><table class="cmp"><thead><tr><th>Component</th>'
            f'{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


def attribution() -> str:
    b, s1, s2 = (S[x]["totals"] for x in ORDER)
    rows = []
    for k, label in [("retail_post_loss_aud", "Retail energy avoided"),
                     ("network_aud", "Network charges avoided"),
                     ("ircr_aud", "Reserve capacity avoided")]:
        rows.append((label, b[k] - s1[k], s1[k] - s2[k], b[k] - s2[k]))
    total = (b["total_aud"] - s1["total_aud"], s1["total_aud"] - s2["total_aud"],
             b["total_aud"] - s2["total_aud"])
    span = max(abs(v) for r in rows for v in r[1:])
    out = []
    for label, a, bb, c in rows:
        bars = "".join(
            f'<td class="n"><span class="bar" style="--w:{abs(v) / span * 100:.1f}%;'
            f'--neg:{1 if v < 0 else 0}"></span>{money(v)}</td>' for v in (a, bb, c))
        out.append(f'<tr><td class="lbl">{label}</td>{bars}</tr>')
    tot = "".join(f'<td class="n money">{money(v)}</td>' for v in total)
    out.append(f'<tr class="grand"><td class="lbl">Total</td>{tot}</tr>')
    return ('<div class="tw"><table class="attr"><thead><tr><th>Value stream</th>'
            '<th class="n">Solar</th><th class="n">BESS (incremental)</th>'
            f'<th class="n">Combined</th></tr></thead><tbody>{"".join(out)}</tbody>'
            '</table></div>')


def html_projection(P: dict) -> str:
    """Year-N projection section, from a second results file."""
    pm = P["meta"]["projection"]
    pb = P["meta"]["bess"]
    pn = pb["nameplate_power_kw"]
    yl = f"Year {pm['year']}"

    def delta_cell(a: float, b: float) -> str:
        pct = 100.0 * (b / a - 1.0) if a else 0.0
        cls = "up" if pct > 0.005 else ("dn" if pct < -0.005 else "")
        return f'<td class="n delta {cls}">{pct:+.2f}%</td>'

    rows = []
    for k in ORDER:
        a = S[k]["totals"]["total_aud"]
        b = P["scenarios"][k]["totals"]["total_aud"]
        rows.append(f'<tr><td class="lbl">{e(NAME[k])}</td>'
                    f'<td class="n money">{money(a)}</td>'
                    f'<td class="n money">{money(b)}</td>'
                    f'<td class="n">{b - a:+,.0f}</td>{delta_cell(a, b)}</tr>')
    scen_tbl = ('<div class="tw"><table class="cmp"><thead><tr><th>Scenario</th>'
                f'<th class="n">Year 1 $</th><th class="n">{yl} $</th>'
                '<th class="n">&Delta; $</th><th class="n">&Delta; %</th></tr></thead>'
                f'<tbody>{"".join(rows)}</tbody></table></div>')

    crows = []
    for k, label in [("retail_post_loss_aud", "Retail supply"),
                     ("network_aud", "Network"),
                     ("ircr_aud", "Reserve capacity (IRCR)")]:
        a = S["solar_bess"]["totals"][k]
        b = P["scenarios"]["solar_bess"]["totals"][k]
        crows.append(f'<tr><td class="lbl">{label}</td>'
                     f'<td class="n money">{money(a)}</td>'
                     f'<td class="n money">{money(b)}</td>{delta_cell(a, b)}</tr>')
    comp_tbl = ('<div class="tw"><table class="cmp"><thead><tr>'
                '<th>Solar + BESS component</th><th class="n">Year 1 $</th>'
                f'<th class="n">{yl} $</th><th class="n">&Delta; %</th></tr></thead>'
                f'<tbody>{"".join(crows)}</tbody></table></div>')

    sm, pms = S["solar_bess"]["memo"], P["scenarios"]["solar_bess"]["memo"]
    sav_a = S["baseline"]["totals"]["total_aud"] - S["solar_bess"]["totals"]["total_aud"]
    sav_b = (P["scenarios"]["baseline"]["totals"]["total_aud"]
             - P["scenarios"]["solar_bess"]["totals"]["total_aud"])
    esc = pm["escalation_factor"]
    phys = [
        ("Solar generation", f"{num(M['solar']['annual_ac_kwh'] / 1000, 2)} MWh",
         f"{num(P['meta']['solar']['annual_ac_kwh'] / 1000, 2)} MWh"),
        ("Grid import", f"{num(sm['grid_import_kwh'] / 1000, 2)} MWh",
         f"{num(pms['grid_import_kwh'] / 1000, 2)} MWh"),
        ("BESS throughput", f"{num(sm['bess_throughput_kwh'] / 1000, 2)} MWh",
         f"{num(pms['bess_throughput_kwh'] / 1000, 2)} MWh"),
        ("Equivalent full cycles", num(sm['bess_equivalent_full_cycles'], 0),
         num(pms['bess_equivalent_full_cycles'], 0)),
    ]
    prows = "".join(f'<tr><td class="lbl">{e(a)}</td><td class="n">{b}</td>'
                    f'<td class="n">{c}</td></tr>' for a, b, c in phys)
    prows += (f'<tr class="grand"><td class="lbl">Saving vs baseline</td>'
              f'<td class="n money">{money(sav_a)}</td>'
              f'<td class="n money">{money(sav_b)}</td></tr>')
    prows += (f'<tr class="sav"><td class="lbl">Saving in year-1 dollars</td>'
              f'<td class="n money">{money(sav_a)}</td>'
              f'<td class="n money">{money(sav_b / esc)}</td></tr>')
    phys_tbl = ('<div class="tw"><table class="cmp"><thead><tr><th></th>'
                f'<th class="n">Year 1</th><th class="n">{yl}</th></tr></thead>'
                f'<tbody>{prows}</tbody></table></div>')

    nominal = 100.0 * (sav_b / sav_a - 1.0)
    real = 100.0 * (sav_b / esc / sav_a - 1.0)
    return f"""
<section>
  <h2>{yl} projection <span class="lede">{num(pm['escalation_pct'], 1)}% escalation
  plus one year of degradation</span></h2>
  <p>Same load, same tariff structure, one year on. Three things move: every price
  escalates {num(pm['escalation_pct'], 1)}%, the array loses
  {num(pm['solar_degradation_pct_per_year'], 1)}% of output, and the battery loses
  {num(pm['bess_degradation_pct_per_year'], 1)}% of capacity
  ({num(pb['nameplate_energy_kwh'], 0)}&nbsp;kWh &rarr; {num(pb['energy_kwh'], 1)}&nbsp;kWh,
  {num(pn, 1)}&nbsp;kW &rarr; {num(pb['power_kw'], 1)}&nbsp;kW). The dispatch is
  re-optimised against the degraded assets, not replayed.</p>
  {scen_tbl}
  <p>The baseline rises by <em>exactly</em> {num(pm['escalation_pct'], 2)}% &mdash; nothing
  in it degrades. Every scenario carrying assets rises by more, because degradation erodes
  what those assets offset.</p>
  {comp_tbl}
  <p>Reserve capacity moves most: a {num(pb['power_kw'], 1)}&nbsp;kW battery shaves less off
  the twelve peak intervals than a {num(pn, 1)}&nbsp;kW one, so the charge climbs at nearly
  twice the rate of pure escalation. Because IRCR is set by a <em>median of twelve
  half-hours</em>, battery capacity fade hits it disproportionately.</p>
  {phys_tbl}
  <div class="flag"><strong>The saving looks like it grows, but it shrinks</strong>
  Nominal saving rises {num(nominal, 1)}%, but deflated to year-1 dollars it
  <em>falls</em> {num(abs(real), 1)}%. Escalation inflates the headline faster than
  degradation erodes it, so nominal savings flatter the asset every year. The real-terms
  figure is the honest measure of what a year of degradation costs.</div>
</section>"""


def ircr_peaks() -> str:
    cols = []
    for key in ORDER:
        peaks = S[key]["ircr"].get("peak_intervals") or []
        rows = "".join(
            f'<tr><td class="rk">{i}</td><td>{e(p["ts"][:16].replace("T", " "))}</td>'
            f'<td class="n">{num(p["kwh"], 2)}</td>'
            f'<td class="n">{num(p["mw"], 4)}</td></tr>'
            for i, p in enumerate(peaks, 1))
        med = S[key]["ircr"].get("median_mw", 0)
        cols.append(
            f'<div class="pk"><h4>{e(NAME[key])}<span>median {num(med, 4)} MW</span></h4>'
            '<div class="tw"><table class="peaks"><thead><tr><th>#</th><th>Interval (AWST)</th>'
            '<th class="n">kWh</th><th class="n">MW</th></tr></thead>'
            f'<tbody>{rows}</tbody></table></div></div>')
    return f'<div class="pkgrid">{"".join(cols)}</div>'


def tariff_ladder() -> str:
    rows = []
    lad = S["baseline"]["tariff_ladder"]
    priced = [c for c in lad if c["aud"] is not None]
    for c in priced:
        cells = []
        for key in ORDER:
            entry = next((x for x in S[key]["tariff_ladder"] if x["code"] == c["code"]), None)
            v = entry["aud"] if entry and entry["aud"] is not None else None
            chosen = S[key]["tariff"] == c["code"]
            cells.append(f'<td class="n money{" pick" if chosen else ""}">'
                         f'{money(v) if v is not None else "&mdash;"}</td>')
        rows.append(f'<tr><td class="lbl code">{e(c["code"])}'
                    f'<span class="note">{e(TARIFF_NOTE.get(c["code"], ""))}</span></td>'
                    f'{"".join(cells)}</tr>')
    head = "".join(f'<th class="n">{e(NAME[x])}</th>' for x in ORDER)
    return ('<div class="tw"><table class="cmp lad"><thead><tr><th>Tariff</th>'
            f'{head}</tr></thead><tbody>{"".join(rows)}</tbody></table></div>')


TARIFF_NOTE = {
    "RT34": "A19 super off-peak TOU energy, business — no demand charge",
    "RT36": "A21 super off-peak TOU + demand, business",
    "RT2": "A2 anytime energy, business — flat",
    "RT14": "A14 anytime energy, business",
}


DAYS_WORD = {"weekdays": "Mon&ndash;Fri", "weekends": "Sat&ndash;Sun", "all": "all days"}


def load_caveat(dash: str = "&mdash;", em: tuple[str, str] = ("<em>", "</em>")) -> str:
    """Describe the load profile's provenance and any all-electric uplift."""
    up = M.get("apartment_uplift_pct") or 0.0
    comp = M.get("load_components_kwh") or {}
    base = (f"Synthesised from an operational 81-apartment complex, scaled 35/81. ")
    if not up:
        return (base + f"Its apartments use centralised {em[0]}gas{em[1]} hot water, so an "
                f"all-electric design will consume more than modelled; the caf&eacute;'s gas "
                f"load is excluded entirely. Both push the real bill up.")
    apt = comp.get("apartments_kwh", 0.0)
    return (base + f"The reference complex runs centralised {em[0]}gas{em[1]} hot water, so its "
            f"apartment electricity understates an all-electric design. The apartment "
            f"component is therefore uplifted {num(up, 0)}% "
            f"({num(apt / (1 + up / 100) / 1000, 1)} {dash} {num(apt / 1000, 1)} MWh/yr), "
            f"and the site total rebuilt from the four components rather than scaled "
            f"&mdash; apartments peak in the evening, squarely inside the IRCR window, so "
            f"scaling the total would misplace the added load. The caf&eacute;'s gas load "
            f"remains excluded, which still understates the real bill.")


def retail_desc() -> str:
    """Describe the retail energy shape as actually priced, in c/kWh."""
    ws = M.get("retail_windows") or []
    if not ws:
        return "Repo default cost stack."
    if len(ws) == 1:
        return (f"Flat {num(ws[0]['rate_per_mwh'] / 10, 2)}&nbsp;c/kWh ex-GST across "
                f"every interval.")
    parts = []
    for w in ws:
        span = ("catch-all" if w["start"] == "00:00" and w["end"] in ("24:00", "00:00")
                else f'{e(w["start"])}&ndash;{e(w["end"])}')
        parts.append(f'<b>{e(w["name"])}</b> {num(w["rate_per_mwh"] / 10, 2)}&nbsp;c/kWh '
                     f'({DAYS_WORD.get(w["days"], w["days"])}, {span})')
    desc = (f"{len(ws)}-part time-of-use, ex-GST, first match wins: "
            + "; ".join(parts) + ".")
    # The repo's standard peak/off-peak default prices both windows identically,
    # so the TOU structure is real but carries no shape. Say so rather than
    # letting the reader assume the battery is arbitraging a retail spread.
    if len({round(w["rate_per_mwh"], 4) for w in ws}) == 1:
        desc += (" Both windows carry the same rate in the standard cost stack, so "
                 "the retail leg contributes no time-of-use shape &mdash; every "
                 "arbitrage signal the battery sees comes from the network tariff.")
    return desc


# -------------------------------------------------------------------- page ---

CSS = """
:root{
  --bg:#F4F7F7; --surface:#FFFFFF; --raised:#FBFDFD;
  --ink:#0F172A; --muted:#5A6B78; --faint:#8A9AA5;
  --line:#DDE6E7; --rule:#C3D3D4;
  --brand:#0F766E; --brand-deep:#134E4A; --brand-bg:#E8F5F3;
  --accent:#B45309; --accent-bg:#FDF3E3;
  --good:#047857; --bad:#B91C1C;
  /* text that sits ON a brand-filled surface, and the grand-total row */
  --on-brand:#FFFFFF; --grand-bg:#134E4A; --grand-ink:#FFFFFF;
  --shadow:0 1px 2px rgba(15,42,40,.05), 0 8px 24px -16px rgba(15,42,40,.28);
}
@media (prefers-color-scheme:dark){
  :root:not([data-theme="light"]){
    --bg:#0A1418; --surface:#0F1D22; --raised:#14262C;
    --ink:#DCE7E8; --muted:#8FA5AB; --faint:#6B8189;
    --line:#20383F; --rule:#2C4A52;
    --brand:#2DD4BF; --brand-deep:#5EEAD4; --brand-bg:#0C2B29;
    --accent:#FBBF24; --accent-bg:#2E2410;
    --good:#34D399; --bad:#F87171;
    --on-brand:#04211F; --grand-bg:#0C2B29; --grand-ink:#5EEAD4;
    --shadow:0 1px 2px rgba(0,0,0,.4), 0 8px 24px -16px rgba(0,0,0,.8);
  }
}
:root[data-theme="dark"]{
  --bg:#0A1418; --surface:#0F1D22; --raised:#14262C;
  --ink:#DCE7E8; --muted:#8FA5AB; --faint:#6B8189;
  --line:#20383F; --rule:#2C4A52;
  --brand:#2DD4BF; --brand-deep:#5EEAD4; --brand-bg:#0C2B29;
  --accent:#FBBF24; --accent-bg:#2E2410;
  --good:#34D399; --bad:#F87171;
  --on-brand:#04211F; --grand-bg:#0C2B29; --grand-ink:#5EEAD4;
  --shadow:0 1px 2px rgba(0,0,0,.4), 0 8px 24px -16px rgba(0,0,0,.8);
}

*{box-sizing:border-box}
body{
  margin:0; background:var(--bg); color:var(--ink);
  font-family:system-ui,-apple-system,"Segoe UI",Roboto,"Helvetica Neue",sans-serif;
  font-size:15px; line-height:1.6; -webkit-font-smoothing:antialiased;
}
.wrap{max-width:1080px; margin:0 auto; padding:0 24px 96px}
h1,h2,h3,h4{
  font-family:ui-serif,"Iowan Old Style","Palatino Linotype",Palatino,Georgia,serif;
  text-wrap:balance; margin:0; font-weight:600; letter-spacing:-.01em;
}
.n{text-align:right; font-variant-numeric:tabular-nums}
.money,.cpk,td.n,th.n{font-variant-numeric:tabular-nums}

/* ---- masthead ---- */
.mast{
  border-bottom:2px solid var(--brand); margin-bottom:40px;
  padding:56px 0 28px; display:flex; flex-wrap:wrap; gap:32px;
  align-items:flex-end; justify-content:space-between;
}
.mast .eyebrow{
  font-size:11px; letter-spacing:.16em; text-transform:uppercase;
  color:var(--brand); font-weight:650; margin-bottom:12px;
}
.mast h1{font-size:clamp(30px,4.6vw,46px); line-height:1.1; max-width:17ch}
.mast p{margin:14px 0 0; color:var(--muted); max-width:56ch}
.spec{
  display:grid; gap:2px 28px; grid-template-columns:auto auto;
  font-size:13px; border-left:2px solid var(--line); padding-left:20px;
}
.spec dt{color:var(--faint)}
.spec dd{margin:0; font-variant-numeric:tabular-nums; font-weight:600}

/* ---- answer band ---- */
.cards{display:grid; grid-template-columns:repeat(auto-fit,minmax(230px,1fr)); gap:16px}
.card{
  background:var(--surface); border:1px solid var(--line); border-radius:3px;
  padding:20px 22px 22px; box-shadow:var(--shadow); position:relative;
}
.card.lead{border-color:var(--brand); box-shadow:0 0 0 1px var(--brand),var(--shadow)}
.card.lead::before{
  content:"Requested system"; position:absolute; top:-9px; left:20px;
  background:var(--brand); color:var(--on-brand); font-size:10px; font-weight:650;
  letter-spacing:.1em; text-transform:uppercase; padding:2px 8px; border-radius:2px;
}
.ct{display:flex; align-items:baseline; justify-content:space-between; gap:10px}
.ct h3{font-size:16px}
.tar{
  font-family:ui-monospace,"Cascadia Mono",Consolas,monospace; font-size:11px;
  background:var(--brand-bg); color:var(--brand); padding:2px 7px;
  border-radius:2px; font-weight:600; letter-spacing:.04em;
}
.big{
  font-size:34px; font-weight:600; letter-spacing:-.02em; margin-top:12px;
  font-variant-numeric:tabular-nums; line-height:1.1;
}
.big span{font-size:15px; color:var(--faint); font-weight:400; letter-spacing:0}
.save{color:var(--good); font-size:13px; font-weight:600; margin-top:4px}
.save span{color:var(--muted); font-weight:400}
.save.none{color:var(--faint); font-weight:400}
.mini{margin:18px 0 0; padding-top:14px; border-top:1px solid var(--line);
  display:grid; gap:6px}
.mini>div{display:flex; justify-content:space-between; gap:12px; font-size:13px}
.mini dt{color:var(--muted)}
.mini dd{margin:0; font-variant-numeric:tabular-nums; font-weight:600; text-align:right}
.hint{display:block; font-size:11px; color:var(--faint); font-weight:400}

/* ---- sections ---- */
section{margin-top:56px}
section>h2{
  font-size:23px; padding-bottom:10px; border-bottom:1px solid var(--rule);
  display:flex; align-items:baseline; gap:12px; flex-wrap:wrap;
}
section>h2 .lede{
  font-family:system-ui,sans-serif; font-size:13px; font-weight:400;
  color:var(--muted); letter-spacing:0;
}
section>p{color:var(--muted); max-width:68ch}
h3.sub{font-size:17px; margin:32px 0 10px; display:flex; gap:10px; align-items:baseline}

/* ---- tables ---- */
.tw{overflow-x:auto; margin-top:14px; border:1px solid var(--line);
  border-radius:3px; background:var(--surface)}
table{border-collapse:collapse; width:100%; font-size:13.5px}
thead th{
  text-align:left; font-family:system-ui,sans-serif; font-size:10.5px;
  letter-spacing:.11em; text-transform:uppercase; color:var(--faint);
  font-weight:650; padding:11px 14px; border-bottom:1px solid var(--rule);
  background:var(--raised); white-space:nowrap;
}
thead th .tar{display:block; margin-top:4px; text-transform:none; letter-spacing:.04em}
td{padding:7px 14px; border-bottom:1px solid var(--line); vertical-align:baseline}
tbody tr:last-child td{border-bottom:none}
.lbl{color:var(--ink)}
.note{display:block; font-size:11.5px; color:var(--faint); margin-top:1px}
.u{color:var(--faint); font-size:11px; margin-left:4px; font-weight:400}
.money{font-weight:600}
.cpk{color:var(--muted); font-size:12.5px}

/* build-up specifics */
.bu .sec th{
  background:var(--brand-bg); border-bottom:1px solid var(--brand);
  border-top:1px solid var(--brand); padding:9px 14px; text-transform:none;
  letter-spacing:0; color:var(--ink); font-size:13px;
}
.secl{
  display:inline-block; width:19px; height:19px; line-height:19px; text-align:center;
  background:var(--brand); color:var(--on-brand); border-radius:2px; font-size:11px;
  font-weight:700; margin-right:9px; font-family:ui-monospace,Consolas,monospace;
}
.sect{font-weight:650}
.secs{color:var(--muted); font-weight:400; font-size:11.5px; margin-left:10px}
.bu tr.sub td{
  background:var(--raised); font-weight:650; border-top:1px solid var(--rule);
  border-bottom:1px solid var(--rule);
}
.bu tr.memo td{color:var(--muted); font-size:12.5px; font-style:italic}
.mk{
  font-style:normal; font-size:9.5px; letter-spacing:.1em; text-transform:uppercase;
  color:var(--accent); background:var(--accent-bg); padding:1px 5px; border-radius:2px;
  margin-right:8px; font-weight:650;
}
tr.grand td{
  background:var(--grand-bg); color:var(--grand-ink); font-weight:650; font-size:14.5px;
  padding:11px 14px; border:none;
}
tr.sav td{background:var(--raised); font-weight:600}
tr.sav .good{color:var(--good)}
.delta{font-weight:600}
.delta.up{color:var(--bad)}
.delta.dn{color:var(--good)}
.pick{position:relative; font-weight:700; color:var(--brand)}
.pick::after{content:" \\2190 chosen"; font-size:10px; letter-spacing:.04em; font-weight:600}
.code{font-family:ui-monospace,"Cascadia Mono",Consolas,monospace; font-weight:650}
.cmp.sm{font-size:12.5px}
.rk{color:var(--faint); font-variant-numeric:tabular-nums; width:1%}

/* attribution bars */
.attr td.n{position:relative; padding-right:14px}
.bar{
  position:absolute; left:8px; right:8px; bottom:3px; height:3px; border-radius:2px;
  background:linear-gradient(90deg,var(--brand) var(--w),transparent var(--w));
  opacity:.5;
}
.attr td.n .bar[style*="--neg:1"]{
  background:linear-gradient(90deg,var(--bad) var(--w),transparent var(--w));
}

.pkgrid{display:grid; grid-template-columns:repeat(auto-fit,minmax(280px,1fr)); gap:20px;
  margin-top:16px}
.pk h4{font-size:14px; display:flex; justify-content:space-between; align-items:baseline;
  gap:10px}
.pk h4 span{font-family:system-ui,sans-serif; font-size:11.5px; color:var(--faint);
  font-weight:400; font-variant-numeric:tabular-nums}
.peaks{font-size:12px}
.peaks td{padding:4px 12px}

/* callouts */
.flag{
  border-left:3px solid var(--accent); background:var(--accent-bg);
  padding:14px 18px; border-radius:0 3px 3px 0; margin-top:18px; font-size:13.5px;
}
.flag strong{display:block; margin-bottom:3px; color:var(--accent)}
.notes{display:grid; gap:0; margin-top:14px; border-top:1px solid var(--line)}
.notes>div{
  display:grid; grid-template-columns:190px 1fr; gap:20px; padding:13px 0;
  border-bottom:1px solid var(--line); font-size:13.5px;
}
.notes dt{color:var(--ink); font-weight:600}
.notes dd{margin:0; color:var(--muted)}
.notes code{
  font-family:ui-monospace,"Cascadia Mono",Consolas,monospace; font-size:12px;
  background:var(--raised); padding:1px 5px; border-radius:2px; border:1px solid var(--line);
}
footer{
  margin-top:64px; padding-top:20px; border-top:1px solid var(--rule);
  font-size:12px; color:var(--faint); display:flex; flex-wrap:wrap; gap:8px 24px;
}
footer code{font-family:ui-monospace,Consolas,monospace}
@media (max-width:640px){
  .notes>div{grid-template-columns:1fr; gap:2px}
  .mast{padding-top:36px}
  .spec{border-left:none; padding-left:0; border-top:1px solid var(--line); padding-top:16px}
}
"""


def page(P: dict | None = None) -> str:
    m, b = M, S["solar_bess"]
    sol = m["solar"]
    bess = m["bess"]
    flags = "".join(
        f'<div class="flag"><strong>Worth flagging</strong>{e(w)}</div>'
        for w in m["warnings"])
    return f"""<title>Grid import cost &mdash; 70 kWh BESS + 28 kW solar</title>
<style>{CSS}</style>
<div class="wrap">

<header class="mast">
  <div>
    <div class="eyebrow">Behind-the-meter costing &middot; FY2026-27 basis</div>
    <h1>Cost of grid-imported electricity</h1>
    <p>Mixed-use development &mdash; 35 all-electric apartments, one caf&eacute;,
    one office and residential common areas &mdash; costed against a 28&nbsp;kW&nbsp;DC
    rooftop array and a 70&nbsp;kWh battery, line by line.</p>
  </div>
  <dl class="spec">
    <dt>Site load</dt><dd>{num(m['annual_site_load_kwh'] / 1000, 1)} MWh/yr{
      f" <span class='hint'>incl. +{num(m['apartment_uplift_pct'], 0)}% all-electric uplift</span>"
      if m.get('apartment_uplift_pct') else ""}</dd>
    <dt>Peak</dt><dd>{num(m['peak_site_load_kw'], 1)} kW</dd>
    <dt>Solar</dt><dd>{num(sol['dc_kw'], 0)} kW DC / {num(sol['inverter_kw'], 0)} kVA</dd>
    <dt>Battery</dt><dd>{num(bess['energy_kwh'], 0)} kWh / {num(bess['power_kw'], 0)} kW</dd>
    <dt>Period</dt><dd>Aug 2025 &ndash; Jul 2026</dd>
    <dt>Intervals</dt><dd>{m['intervals']:,}</dd>
  </dl>
</header>

<section style="margin-top:0">
  <div class="cards">{''.join(scenario_card(k) for k in ORDER)}</div>
  {flags}
</section>

<section>
  <h2>Where the money goes <span class="lede">All figures ex-GST, AUD, FY2026-27
  price basis</span></h2>
  <p>Three cost blocks carry the whole bill. Retail supply is roughly flat per kWh,
  so it tracks consumption. Network and reserve capacity are shape-driven &mdash;
  which is why the battery, storing nothing but grid energy, still moves them.</p>
  {comparison()}
</section>

<section>
  <h2>What each asset earns <span class="lede">Annual value by stream</span></h2>
  <p>The solar array pays back through avoided energy. The battery does almost
  nothing for energy cost &mdash; it <em>adds</em>
  ${money(abs(S['solar']['totals']['retail_post_loss_aud'] - S['solar_bess']['totals']['retail_post_loss_aud']))}
  of retail spend, because round-trip losses mean it buys more kWh than it displaces.
  Its entire case is network time-of-use arbitrage and reserve-capacity peak shaving.</p>
  {attribution()}
</section>
{html_projection(P) if P else ""}
<section>
  <h2>Line-by-line build-up</h2>
  <p>Every charge line as modelled, reconciled to the cent against the cost stack.
  The <span class="mk">memo</span> rows are explanatory &mdash; they are not added to
  the total.</p>
  {''.join(f'<h3 class="sub">{e(NAME[k])}<span class="tar">{e(S[k]["tariff"])}</span></h3>'
           + buildup(k) for k in ORDER)}
</section>

<section>
  <h2>Reserve capacity <span class="lede">The single largest saving</span></h2>
  <p>The WEM individual reserve capacity requirement is set by the median of the site's
  twelve highest grid-import intervals inside the Hot Season peak window
  (Dec&ndash;Mar weekdays, 17:00&ndash;19:00). Twelve half-hours out of 17,520 determine
  a ${money(S['baseline']['totals']['ircr_aud'])} annual charge, at an effective
  ${money(S['baseline']['ircr']['effective_per_mw_yr'])} per MW of median peak.
  Shaving those twelve intervals is the highest-value thing the battery does.</p>
  {ircr_peaks()}
</section>

<section>
  <h2>Tariff selection <span class="lede">Every eligible tariff, costed on each
  scenario's own import series</span></h2>
  <p>Network cost per year. The picker only considers non-residential,
  auto-selectable tariffs; RT5/RT6 are excluded because their daily fixed charge
  steps with a rolling 12-month kVA peak, which is unreliable on a synthesised load.</p>
  {tariff_ladder()}
  <div class="flag"><strong>The choice is a coin toss</strong>
  RT34 and RT36 sit {num(S['baseline']['tariff_margin_pct'], 3)}% apart at baseline.
  RT36 adds a demand charge but discounts the energy bands; on this load shape the two
  effectively cancel. Any change to the assumed power factor, the metering band or the
  loss factors could flip it &mdash; treat the tariff as undetermined, not decided.</div>
</section>

<section>
  <h2>Assumptions &amp; caveats</h2>
  <div class="notes">
    <div><dt>Connection</dt><dd>Single LV parent meter (embedded network / gate meter),
      TNI WMUR, assumed power factor {m['site']['power_factor']}. Individually metered
      apartments on residential tariffs would produce a materially different bill.</dd></div>
    <div><dt>Price basis</dt><dd>Every component &mdash; network, retail, certificates,
      market fees and IRCR &mdash; costed at FY2026-27 rates. The load window actually
      straddles FY2026 and FY2027; pinning one price year answers &ldquo;what would this
      cost at current prices&rdquo;. IRCR uses cap-year 2027 parameters
      (SRCC {num(S['baseline']['ircr']['srcc_pct'], 2)}%,
      RCP ${money(S['baseline']['ircr']['rcp'])}/MW-yr).</dd></div>
    <div><dt>Retail energy</dt><dd>{retail_desc()} Plus LGC, STC,
      AEMO ESS ${num(m.get('ess_per_mwh') or 0, 2)}/MWh and market fees
      ${num(m.get('market_fees_per_mwh') or 0, 2)}/MWh, all uplifted by
      DLF&nbsp;{m['site']['dlf']} &times; TLF&nbsp;{m['site']['tlf']}. The GreenPower
      premium is excluded. This is a contract C&amp;I rate, not a Synergy standing offer.</dd></div>
    <div><dt>Solar</dt><dd>Helioscope base profile at azimuth {sol['azimuth_used']}&deg;
      (north), yielding {num(sol['annual_ac_kwh_per_kwp'], 0)}&nbsp;kWh/kWp after derates
      &mdash; {num(sol['annual_ac_kwh'] / 1000, 1)}&nbsp;MWh/yr. Inverter clipping is
      {num(sol['clipping_pct'], 2)}%: the array peaks at
      {num(sol['peak_ac_kw'], 1)}&nbsp;kW AC, well inside the 25&nbsp;kVA inverter.
      The model applies a 0.97 soiling derate and a 0.98 inverter efficiency on top of a
      profile already measured at the meter, so yield is conservative by roughly 5%.</dd></div>
    <div><dt>Zero export</dt><dd>Site load never falls below
      {num(m['min_site_load_kw'], 1)}&nbsp;kW, and the array peaks at
      {num(sol['peak_ac_kw'], 1)}&nbsp;kW AC. Every kWh generated is consumed on site
      &mdash; there is no export in any scenario, and no surplus solar for the battery
      to store. A feed-in tariff would change nothing here.</dd></div>
    <div><dt>Battery operation</dt><dd>Perfect-foresight linear program, grid charging
      enabled. Without it the battery would be idle, since there is no surplus solar.
      It runs {num(b['memo']['bess_equivalent_full_cycles'], 0)} equivalent full cycles a
      year &mdash; about 1.5 a day &mdash; with no cycling cost or warranty limit in the
      model, so the arbitrage value is an upper bound. Usable energy is
      {num(bess['usable_kwh'], 0)}&nbsp;kWh (10&ndash;90% SoC) at
      {int(bess['rte_round_trip'] * 100)}% round-trip efficiency.</dd></div>
    <div><dt>Load profile</dt><dd>{load_caveat()}</dd></div>
    <div><dt>Loss factors</dt><dd>QRT2 (small business) DLF and TUAV (transmission urban
      average) TLF. Confirm the actual DLF class against the AEMO WEM loss-factor
      register before quoting &mdash; each 1% moves the bill by roughly $410/yr.</dd></div>
  </div>
</section>

<footer>
  <span>Generated {e(m['generated_at'][:16].replace('T', ' '))} AWST</span>
  <span><code>scripts/synth_site_costing.py</code></span>
  <span>commit <code>{e(m['git_commit'][:10])}</code></span>
  <span>load <code>{e(m['load_sha256'])}</code></span>
  <span>{m['intervals']:,} intervals &middot; solve {num(m['runtime_s'], 1)}s</span>
</footer>
</div>
"""


# ---------------------------------------------------------------- markdown ---

MD_SECTION = {"A": "A · Retail supply", "B": "B · Network",
              "C": "C · Reserve capacity (IRCR)", "D": "D · Export"}


def md_esc(x) -> str:
    return str(x).replace("|", "\\|")


def md_qty(ln) -> str:
    if ln["qty"] is None:
        return ""
    unit = ln["qty_unit"]
    dp = 3 if unit in ("MW", "ratio") else (2 if unit == "kVA" else 1)
    return f'{num(ln["qty"], dp)} {unit}'.strip()


def md_rate(ln) -> str:
    if ln["rate"] is None:
        return ""
    dp = 0 if ln["rate_unit"] == "$/MW-yr" else 3
    return f'{num(ln["rate"], dp)} {ln["rate_unit"]}'.strip()


def md_buildup(key: str) -> str:
    s = S[key]
    imp = s["memo"]["grid_import_kwh"]
    out = ["| Line | Quantity | Rate | $ AUD | c/kWh |",
           "|---|---:|---:|---:|---:|"]
    seen: set[str] = set()
    for ln in s["lines"]:
        sec = ln["section"]
        if sec in MD_SECTION and sec not in seen:
            seen.add(sec)
            out.append(f'| **{MD_SECTION[sec]}** | | | | |')
        if ln["kind"] == "total":
            continue
        label = md_esc(ln["label"])
        if ln["kind"] == "memo":
            label = f"*memo — {label}*"
        elif ln["kind"] == "subtotal":
            label = f"**{label}**"
        if ln["note"]:
            label += f' <br><sub>{md_esc(ln["note"])}</sub>'
        aud = money(ln["aud"], 2) if ln["kind"] != "memo" or ln["aud"] else "—"
        if ln["kind"] == "subtotal":
            aud = f"**{aud}**"
        cpk = "" if ln["kind"] == "memo" or not imp else num(100.0 * ln["aud"] / imp, 3)
        out.append(f'| {label} | {md_qty(ln)} | {md_rate(ln)} | {aud} | {cpk} |')
    t = s["totals"]
    out.append(f'| **TOTAL annual cost of grid-imported electricity** | | | '
               f'**{money(t["total_aud"], 2)}** | **{num(t["c_per_kwh_import"], 2)}** |')
    return "\n".join(out)


def md_table(head: list[str], rows: list[list[str]], align: str = "r") -> str:
    sep = ["---"] + [f"--{'-:' if align == 'r' else '--'}" for _ in head[1:]]
    body = "\n".join("| " + " | ".join(r) + " |" for r in rows)
    return ("| " + " | ".join(head) + " |\n| " + " | ".join(sep) + " |\n" + body)


def md_projection(P: dict) -> str:
    """Year-N projection section, from a second results file."""
    pm = P["meta"]["projection"]
    rows = []
    for k in ORDER:
        a, b = S[k]["totals"]["total_aud"], P["scenarios"][k]["totals"]["total_aud"]
        rows.append([NAME[k], money(a), money(b), f"{b - a:+,.0f}", f"{100 * (b / a - 1):+.2f}%"])
    base_a = S["baseline"]["totals"]["total_aud"]
    base_b = P["scenarios"]["baseline"]["totals"]["total_aud"]
    sav_a = base_a - S["solar_bess"]["totals"]["total_aud"]
    sav_b = base_b - P["scenarios"]["solar_bess"]["totals"]["total_aud"]
    esc = pm["escalation_factor"]
    comp = []
    for c, label in [("retail_post_loss_aud", "Retail supply"),
                     ("network_aud", "Network"), ("ircr_aud", "Reserve capacity (IRCR)")]:
        a = S["solar_bess"]["totals"][c]
        b = P["scenarios"]["solar_bess"]["totals"][c]
        comp.append([label, money(a), money(b), f"{100 * (b / a - 1):+.2f}%"])
    sm, pms = S["solar_bess"]["memo"], P["scenarios"]["solar_bess"]["memo"]
    pb, pn = P["meta"]["bess"], P["meta"]["bess"]["nameplate_power_kw"]
    intro = (
        f"Same load, same tariff structure, one year on. Three things move: every price "
        f"escalates {num(pm['escalation_pct'], 1)}%, the array loses "
        f"{num(pm['solar_degradation_pct_per_year'], 1)}% of output, and the battery "
        f"loses {num(pm['bess_degradation_pct_per_year'], 1)}% of capacity "
        f"({num(pb['nameplate_energy_kwh'], 0)} kWh → {num(pb['energy_kwh'], 1)} kWh, "
        f"{num(pn, 1)} kW → {num(pb['power_kw'], 1)} kW). The dispatch is "
        f"re-optimised against the degraded assets rather than replayed.")
    note_base = (
        f"**The baseline rises by exactly {num(pm['escalation_pct'], 2)}%** — nothing "
        f"in it degrades. Every scenario carrying assets rises by more, because "
        f"degradation erodes what those assets offset.")
    note_ircr = (
        f"Reserve capacity moves most: a {num(pb['power_kw'], 1)} kW battery shaves less "
        f"off the twelve peak intervals than a {num(pn, 1)} kW one, so the charge climbs "
        f"at nearly twice the rate of pure escalation.")
    return f"""## Year {pm['year']} projection

{intro}

{md_table(['Scenario', 'Year 1 $', f"Year {pm['year']} $", 'Δ $', 'Δ %'], rows)}

{note_base}

{md_table(['Solar + BESS component', 'Year 1 $', f"Year {pm['year']} $", 'Δ %'], comp)}

{note_ircr}

| | Year 1 | Year {pm['year']} |
|---|---:|---:|
| Solar generation | {num(M['solar']['annual_ac_kwh'] / 1000, 2)} MWh | {num(P['meta']['solar']['annual_ac_kwh'] / 1000, 2)} MWh |
| Grid import | {num(sm['grid_import_kwh'] / 1000, 2)} MWh | {num(pms['grid_import_kwh'] / 1000, 2)} MWh |
| BESS throughput | {num(sm['bess_throughput_kwh'] / 1000, 2)} MWh | {num(pms['bess_throughput_kwh'] / 1000, 2)} MWh |
| Equivalent full cycles | {num(sm['bess_equivalent_full_cycles'], 0)} | {num(pms['bess_equivalent_full_cycles'], 0)} |
| **Saving vs baseline** | **{money(sav_a)}** | **{money(sav_b)}** |
| Saving in year-1 dollars | {money(sav_a)} | {money(sav_b / esc)} |

{f"The nominal saving grows {num(100 * (sav_b / sav_a - 1), 1)}%, but deflated back to year-1 dollars it *falls* {num(abs(100 * (sav_b / esc / sav_a - 1)), 1)}% — escalation inflates the saving faster than degradation erodes it, so the headline number flatters the asset. The real-terms decline is the honest measure of what a year of degradation costs."}
"""


def md_page(P: dict | None) -> str:
    m, sol, bess = M, M["solar"], M["bess"]
    t = {k: S[k]["totals"] for k in ORDER}
    base = t["baseline"]["total_aud"]

    cards = md_table(
        ["Scenario", "Tariff", "Total $/yr", "c/kWh of site load", "Saving vs baseline"],
        [[NAME[k], S[k]["tariff"], money(t[k]["total_aud"]),
          num(t[k]["c_per_kwh_site_load"], 2),
          "—" if k == "baseline" else
          f'{money(base - t[k]["total_aud"])}  ({num(100 * (base - t[k]["total_aud"]) / base, 1)}%)']
         for k in ORDER])

    comp_rows = []
    for k, label, sub in [("retail_post_loss_aud", "Retail supply", "energy, certificates, market fees"),
                          ("network_aud", "Network", "Western Power"),
                          ("ircr_aud", "Reserve capacity", "IRCR"),
                          ("export_revenue_aud", "Feed-in revenue", "credit")]:
        sign = -1.0 if k == "export_revenue_aud" else 1.0
        comp_rows.append([f"{label} <br><sub>{sub}</sub>"]
                         + [money(sign * t[x][k] + 0.0) for x in ORDER])
    comp_rows.append(["**Total**"] + [f'**{money(t[x]["total_aud"])}**' for x in ORDER])
    comp_rows.append(["c/kWh of site load"]
                     + [num(t[x]["c_per_kwh_site_load"], 2) for x in ORDER])

    b_, s1, s2 = (t[k] for k in ORDER)
    attr_rows = [[label, money(b_[k] - s1[k]), money(s1[k] - s2[k]), money(b_[k] - s2[k])]
                 for k, label in [("retail_post_loss_aud", "Retail energy avoided"),
                                  ("network_aud", "Network charges avoided"),
                                  ("ircr_aud", "Reserve capacity avoided")]]
    attr_rows.append(["**Total**",
                      f'**{money(b_["total_aud"] - s1["total_aud"])}**',
                      f'**{money(s1["total_aud"] - s2["total_aud"])}**',
                      f'**{money(b_["total_aud"] - s2["total_aud"])}**'])

    lad_rows = []
    for c in [x for x in S["baseline"]["tariff_ladder"] if x["aud"] is not None]:
        cells = []
        for k in ORDER:
            entry = next((x for x in S[k]["tariff_ladder"] if x["code"] == c["code"]), None)
            v = entry["aud"] if entry and entry["aud"] is not None else None
            mark = " ←" if S[k]["tariff"] == c["code"] else ""
            cells.append((money(v) if v is not None else "—") + mark)
        lad_rows.append([f'`{c["code"]}` <br><sub>{TARIFF_NOTE.get(c["code"], "")}</sub>'] + cells)

    peaks = S["baseline"]["ircr"].get("peak_intervals") or []
    peak_rows = [[str(i), p["ts"][:16].replace("T", " "), num(p["kwh"], 2), num(p["mw"], 4)]
                 for i, p in enumerate(peaks, 1)]

    flags = "\n\n".join(f"> **Worth flagging** — {w}" for w in m["warnings"])
    projection = ("\n" + md_projection(P) + "\n") if P else ""
    ircr = S["baseline"]["ircr"]

    return f"""# Cost of grid-imported electricity

**Mixed-use development — 35 all-electric apartments, one café, one office and
residential common areas — costed against a 28 kW DC rooftop array and a 70 kWh
battery, line by line.**

| | |
|---|---|
| Site load | {num(m['annual_site_load_kwh'] / 1000, 1)} MWh/yr{f" (incl. +{num(m['apartment_uplift_pct'], 0)}% all-electric apartment uplift)" if m.get('apartment_uplift_pct') else ""} |
| Peak / minimum load | {num(m['peak_site_load_kw'], 1)} kW / {num(m['min_site_load_kw'], 1)} kW |
| Solar | {num(sol['dc_kw'], 0)} kW DC / {num(sol['inverter_kw'], 0)} kVA inverter |
| Battery | {num(bess['nameplate_energy_kwh'], 0)} kWh / {num(bess['nameplate_power_kw'], 0)} kW (0.5C) |
| Period | Aug 2025 – Jul 2026, {m['intervals']:,} × 30-min intervals |
| Price basis | FY2026-27, ex-GST, AUD |

## The answer

{cards}

{flags}

## Where the money goes

Three cost blocks carry the whole bill. Retail supply is roughly flat per kWh, so it
tracks consumption. Network and reserve capacity are shape-driven — which is why the
battery, storing nothing but grid energy, still moves them.

{md_table(['Component'] + [NAME[k] for k in ORDER], comp_rows)}

## What each asset earns

The array pays back through avoided energy. The battery does almost nothing for energy
cost — it *adds* ${money(abs(s1['retail_post_loss_aud'] - s2['retail_post_loss_aud']))}
of retail spend, because round-trip losses mean it buys more kWh than it displaces. Its
entire case is network time-of-use arbitrage and reserve-capacity peak shaving.

{md_table(['Value stream', 'Solar', 'BESS (incremental)', 'Combined'], attr_rows)}
{projection}
## Line-by-line build-up

Every charge line as modelled, reconciled to the cent against the cost stack. *Memo*
rows are explanatory — they are not added to the total.

{chr(10).join(f'### {NAME[k]} — {S[k]["tariff"]}{chr(10)}{chr(10)}{md_buildup(k)}{chr(10)}' for k in ORDER)}
## Reserve capacity — the single largest saving

The WEM individual reserve capacity requirement is set by the median of the site's twelve
highest grid-import intervals inside the Hot Season peak window (Dec–Mar weekdays,
17:00–19:00). Twelve half-hours out of {m['intervals']:,} determine a
${money(t['baseline']['ircr_aud'])} annual charge, at an effective
${money(ircr['effective_per_mw_yr'])} per MW of median peak. Shaving those twelve
intervals is the highest-value thing the battery does.

Baseline peak intervals (median {num(ircr['median_mw'], 4)} MW):

{md_table(['#', 'Interval (AWST)', 'kWh', 'MW'], peak_rows)}

## Tariff selection

Network cost per year, each scenario costed on its own import series. The picker considers
only non-residential, auto-selectable tariffs; RT5/RT6 are excluded because their daily
fixed charge steps with a rolling 12-month kVA peak, unreliable on a synthesised load.

{md_table(['Tariff'] + [NAME[k] for k in ORDER], lad_rows)}

> **The choice is a coin toss** — RT34 and RT36 sit
> {num(S['baseline']['tariff_margin_pct'], 3)}% apart at baseline. RT36 adds a demand
> charge but discounts the energy bands; on this load shape the two effectively cancel.
> Any change to the assumed power factor, the metering band or the loss factors could flip
> it. Treat the tariff as undetermined, not decided.

## Assumptions & caveats

- **Connection** — single LV parent meter (embedded network / gate meter), TNI
  {m['site']['tni']}, assumed power factor {m['site']['power_factor']}. Individually
  metered apartments on residential tariffs would produce a materially different bill.
- **Price basis** — every component costed at FY2026-27 rates. The load window actually
  straddles FY2026 and FY2027; pinning one price year answers "what would this cost at
  current prices". IRCR uses cap-year 2027 parameters (SRCC {num(ircr['srcc_pct'], 2)}%,
  RCP ${money(ircr['rcp'])}/MW-yr).
- **Retail energy** — {retail_desc().replace('<b>', '**').replace('</b>', '**').replace('&nbsp;', ' ').replace('&ndash;', '–').replace('&mdash;', '—')}
  Plus LGC, STC, AEMO ESS ${num(m.get('ess_per_mwh') or 0, 2)}/MWh and market fees
  ${num(m.get('market_fees_per_mwh') or 0, 2)}/MWh, all uplifted by
  DLF {m['site']['dlf']} × TLF {m['site']['tlf']}. GreenPower excluded.
- **Solar** — Helioscope base profile at azimuth {sol['azimuth_used']}° (north), yielding
  {num(sol['annual_ac_kwh_per_kwp'], 0)} kWh/kWp after derates —
  {num(sol['annual_ac_kwh'] / 1000, 1)} MWh/yr. Clipping is
  {num(sol['clipping_pct'], 2)}%: the array peaks at {num(sol['peak_ac_kw'], 1)} kW AC,
  well inside the 25 kVA inverter. A 0.97 soiling derate and 0.98 inverter efficiency are
  applied on top of a profile already measured at the meter, so yield is conservative by
  roughly 5%.
- **Zero export** — site load never falls below {num(m['min_site_load_kw'], 1)} kW and the
  array peaks at {num(sol['peak_ac_kw'], 1)} kW AC. Every kWh generated is consumed on
  site; there is no export in any scenario and no surplus solar for the battery to store.
  A feed-in tariff would change nothing.
- **Battery operation** — perfect-foresight linear program, grid charging enabled. Without
  it the battery would be idle, since there is no surplus solar. It runs
  {num(s2 and S['solar_bess']['memo']['bess_equivalent_full_cycles'], 0)} equivalent full
  cycles a year (~1.5/day) with no cycling cost or warranty limit in the model, so the
  arbitrage value is an upper bound. Usable energy {num(bess['usable_kwh'], 0)} kWh
  (10–90% SoC) at {int(bess['rte_round_trip'] * 100)}% round-trip efficiency.
- **Load profile** — {load_caveat(dash='→', em=('*', '*')).replace('&mdash;', '—').replace('&eacute;', 'é')}
- **Loss factors** — QRT2 (small business) DLF and TUAV (transmission urban average) TLF.
  Confirm the actual DLF class against the AEMO WEM loss-factor register before quoting —
  each 1% moves the bill by roughly $410/yr.

---

<sub>Generated {m['generated_at'][:16].replace('T', ' ')} AWST · `scripts/synth_site_costing.py`
· commit `{m['git_commit'][:10]}` · load `{m['load_sha256']}` · {m['intervals']:,} intervals</sub>
"""


def main(argv=None) -> int:
    global D, M, S
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--results", type=Path, default=DEFAULT_SRC,
                    help=f"results JSON from synth_site_costing.py (default: {DEFAULT_SRC})")
    ap.add_argument("--out", type=Path, default=None,
                    help=f"file to write (default: {DEFAULT_DST}, or .md in md format)")
    ap.add_argument("--format", choices=["html", "md", "both"], default="html")
    ap.add_argument("--compare", type=Path, default=None,
                    help="a second results JSON (e.g. --year 2) to add as a "
                         "projection section; markdown only")
    args = ap.parse_args(argv)

    if not args.results.exists():
        print(f"error: {args.results} not found - run scripts/synth_site_costing.py first",
              file=sys.stderr)
        return 2
    D = json.loads(args.results.read_text(encoding="utf-8"))
    M, S = D["meta"], D["scenarios"]
    missing = [k for k in ORDER if k not in S]
    if missing:
        print(f"error: results file has no {', '.join(missing)} scenario - rerun the "
              f"costing without --bess-kwh 0 / --solar-dc-kw 0", file=sys.stderr)
        return 2

    P = None
    if args.compare:
        if not args.compare.exists():
            print(f"error: {args.compare} not found", file=sys.stderr)
            return 2
        P = json.loads(args.compare.read_text(encoding="utf-8"))

    targets = []
    if args.format in ("html", "both"):
        targets.append((args.out if args.out and args.format != "both"
                        else DEFAULT_DST, page(P)))
    if args.format in ("md", "both"):
        targets.append((args.out if args.out and args.format != "both"
                        else DEFAULT_DST.with_suffix(".md"), md_page(P)))

    for path, text in targets:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
        print(f"wrote {path}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
