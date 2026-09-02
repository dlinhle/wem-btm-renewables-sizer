"""Basis of preparation for slide 4 of the tenant value-proposition deck.

Every figure on that slide is derived, not typed. This renders the derivation:
where the consumption comes from, how the half-hourly solar allocation works,
how each cost-stack component becomes a c/kWh rate, and how the published
numbers move to the new ones.

Pure renderer over the workings written by ``gen_maker_tenant_pptx.py
--json-out``. No external assets; colours from
:mod:`wem_solar_bess_optimiser.branding`.

    python scripts/gen_maker_slide_basis_report.py \\
        --workings <run>/slide4_RT6.json --alt <run>/slide4_RT36.json \\
        --out <run>/Maker_slide4_basis.html
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wem_solar_bess_optimiser import branding as B  # noqa: E402
from _svg_charts import (  # noqa: E402
    esc, legend, money, nice_ticks, num, pct, stacked_chart_n, table,
)


def c(x, dp=2):
    return num(x, dp) + " c"


def kwh(x):
    return num(x, 0) + " kWh"


def build(d: dict, alt: dict | None, fragment: bool, title: str | None) -> str:
    inp, r, e = d["inputs"], d["retail"], d["embedded"]
    pub, wi = d["published"], d["worked_interval"]
    br = d["bridge"]

    tiles = [
        ("Tenant consumption", "%s MWh" % num(r["annual_kwh"] / 1000, 1),
         "%.1f%% of the site's %s MWh, from the synthesised profile"
         % (d["tenant_share_pct"], num(d["site_annual_kwh"] / 1000, 0))),
        ("Allocated from solar", pct(e["solar_pct"], 0),
         "%s, allocated half hour by half hour" % kwh(e["solar_kwh"])),
        ("Retail comparison", "%s c/kWh" % num(r["unit_c"], 2),
         "%s a year buying from the grid" % money(r["total_aud"])),
        ("Inside the network", "%s c/kWh" % num(e["unit_c"], 2),
         "%s a year &mdash; a benefit of %s" % (money(e["total_aud"]),
                                                money(d["benefit_aud"]))),
    ]
    tile_html = "".join(
        '<div class=tile><div class=tl>%s</div><div class=tv>%s</div>'
        '<div class=ts>%s</div></div>' % (esc(t), v, s) for t, v, s in tiles)

    # ---- bridge chart ------------------------------------------------------
    blabels = [s["label"] for s in br]
    bvals = [s["benefit_aud"] for s in br]
    lo = min(min(bvals) * 1.15, 0)
    byt, btop = nice_ticks(max(bvals) * 1.15, 5, lo)
    ch_bridge = stacked_chart_n(
        ["1", "2", "3", "4", "5"][:len(br)],
        [("Benefit", bvals, "s0")], btop, byt, "step", "$/yr",
        xunit="", fmt=money, w=980, h=320, show_total=False)

    t_bridge = table(
        ["#", "Change", "Retail cost", "Network cost", "Benefit", "Move"],
        [[str(i + 1), esc(s["label"]), money(s["retail_aud"]),
          money(s["embedded_aud"]),
          '<span class="%s">%s</span>' % ("good" if s["benefit_aud"] > 0 else "bad",
                                          money(s["benefit_aud"])),
          "&mdash;" if i == 0 else
          '<span class="%s">%s</span>' % (
              "good" if s["benefit_aud"] > br[i - 1]["benefit_aud"] else "bad",
              money(s["benefit_aud"] - br[i - 1]["benefit_aud"]))]
         for i, s in enumerate(br)],
        caption="Each step re-prices only what that change touches, so the whole "
                "move from the published benefit to the new one is attributable.")

    # ---- retail ------------------------------------------------------------
    t_retail = table(
        ["Charge", "Volume", "Rate", "Cost", "How the volume was derived"],
        [["On-peak", kwh(r["on_peak_kwh"]), "%s c/kWh" % num(r["on_peak_c"], 2),
          money(r["on_peak_aud"]),
          "tenant load in %s" % esc(inp["peak_window"])],
         ["Off-peak", kwh(r["off_peak_kwh"]), "%s c/kWh" % num(r["off_peak_c"], 2),
          money(r["off_peak_aud"]), "all other half hours"],
         ["100% GreenPower", kwh(r["annual_kwh"]),
          "%s c/kWh" % num(r["greenpower_c"], 4), money(r["greenpower_aud"]),
          "every kWh consumed"],
         ["<b>Total</b>", "<b>%s</b>" % kwh(r["annual_kwh"]),
          "<b>%s c/kWh</b>" % num(r["unit_c"], 2),
          "<b>%s</b>" % money(r["total_aud"]), "excludes daily supply charges"]],
        caption="Retail rates are unchanged from the published deck except "
                "GreenPower. Peak is %s; everything else is off-peak."
                % esc(inp["peak_window"]))

    # ---- allocation --------------------------------------------------------
    t_worked = table(
        ["Step", "Value", "Where it comes from"],
        [["Site load in the interval", kwh(wi["site_load_kwh"]),
          "sum of all five tenancies in the synthesised profile"],
         ["Tenant load in the interval", kwh(wi["tenant_load_kwh"]),
          "the tenant's own column"],
         ["Tenant share", pct(wi["share_pct"], 2),
          "tenant load &divide; site load, <i>for this interval</i>"],
         ["Site grid import", kwh(wi["site_grid_import_kwh"]),
          "from the dispatch after solar and battery"],
         ["Site renewable to load", kwh(wi["site_renewable_kwh"]),
          "site load &minus; site grid import"],
         ["<b>Tenant allocated from solar</b>",
          "<b>%s</b>" % kwh(wi["tenant_renewable_kwh"]),
          "<b>site renewable &times; tenant share</b>"],
         ["<b>Tenant allocated from grid</b>",
          "<b>%s</b>" % kwh(wi["tenant_grid_kwh"]),
          "<b>tenant load &minus; tenant allocated solar</b>"]],
        right_from=1,
        caption="One interval, %s, worked end to end. The same arithmetic runs "
                "on all 17,520 half hours and the results are summed."
                % esc(str(wi["timestamp"])))

    # ---- site unit rates ---------------------------------------------------
    comp = d["site_component_aud"]
    t_rates = table(
        ["Component", "Site annual cost", "&divide; site grid import", "Rate",
         "Published rate"],
        [[esc(label), money(comp[label]), kwh(d["site_import_kwh"]),
          "<b>%s c/kWh</b>" % num(rate, 2),
          "%s c" % num(pub["components_c"].get(label), 2)
          if pub["components_c"].get(label) is not None else "&mdash;"]
         for label, rate in e["lines"]]
        + [["<b>Total</b>", "<b>%s</b>" % money(d["site_cost_total_aud"]),
            "<b>%s</b>" % kwh(d["site_import_kwh"]),
            "<b>%s c/kWh</b>" % num(e["total_c"], 2),
            "<b>%s c</b>" % num(pub["site_rate_c"], 2)]],
        caption="Each component of the site's own electricity bill, divided by the "
                "site's residual grid import. These are site-wide rates; the tenant "
                "pays them on its allocated grid share.")

    t_embed = table(
        ["Charge", "Volume", "Rate", "Cost", "Basis"],
        [["Import electricity", kwh(e["grid_kwh"]),
          "%s c/kWh" % num(e["total_c"], 2), money(e["import_aud"]),
          "site unit rates above, on the tenant's grid allocation"],
         ["Solar electricity", kwh(e["solar_kwh"]),
          "%s c/kWh" % num(e["solar_c"], 2), money(e["solar_aud"]),
          "PPA price escalated to the operation start"],
         ["Import management", kwh(e["grid_kwh"]),
          "%s c/kWh" % num(e["mgmt_c"], 2), money(e["mgmt_aud"]),
          "unchanged from the published deck"],
         ["<b>Total</b>", "<b>%s</b>" % kwh(e["annual_kwh"]),
          "<b>%s c/kWh</b>" % num(e["unit_c"], 2),
          "<b>%s</b>" % money(e["total_aud"]), "excludes daily supply charges"]],
        caption="What the tenant pays inside the embedded network.")

    # ---- alternative tariff ------------------------------------------------
    alt_html = ""
    if alt:
        ae = alt["embedded"]
        t_alt = table(
            ["", esc(d["tariff"]), esc(alt["tariff"]), "Difference"],
            [["Site grid rate", "%s c/kWh" % num(e["total_c"], 2),
              "%s c/kWh" % num(ae["total_c"], 2),
              "%s c" % num(ae["total_c"] - e["total_c"], 2)],
             ["Import electricity charge", money(e["import_aud"]),
              money(ae["import_aud"]), money(ae["import_aud"] - e["import_aud"])],
             ["Total inside the network", money(e["total_aud"]),
              money(ae["total_aud"]), money(ae["total_aud"] - e["total_aud"])],
             ["<b>Benefit</b>", "<b>%s</b>" % money(d["benefit_aud"]),
              "<b>%s</b>" % money(alt["benefit_aud"]),
              "<b>%s</b>" % money(alt["benefit_aud"] - d["benefit_aud"])]],
            caption="Only the network component differs; energy, capacity, levies, "
                    "the solar price and the tenant's allocation are identical.")
        alt_html = """
<h2>The two versions</h2>
<p>The decks differ in one input only: the network tariff the site's residual import is
priced on. Everything else &mdash; the load, the dispatch, the allocation, the solar
price &mdash; is shared, which is why only the network line moves.</p>
%s""" % t_alt

    # ---- CSS ---------------------------------------------------------------
    L, D_ = B.CHART_SERIES, B.CHART_SERIES_DARK
    dark = ("--bg:#0B1120;--surface:#111A2C;--ink:#E2E8F0;--muted:#94A3B8;"
            "--line:#26334D;--brand:#2DD4BF;--brand-strong:#134E4A;--brand-bg:#0C2B29;"
            "--good:#34D399;--bad:#F87171;--warn:#FBBF24;--warn-bg:#33240A;"
            + "".join("--s%d:%s;" % (i, D_[i]) for i in range(6)) + "color-scheme:dark;")
    css = """
:root{--bg:%s;--surface:%s;--ink:%s;--muted:%s;--line:%s;--brand:%s;--brand-strong:%s;
 --brand-bg:%s;--good:%s;--bad:%s;--warn:%s;--warn-bg:%s;%scolor-scheme:light;}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){%s}}
:root[data-theme=dark]{%s}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:0 24px 72px}
header{background:linear-gradient(135deg,var(--brand) 0%%,var(--brand-strong) 100%%);
 color:#fff;padding:40px 24px 34px;margin-bottom:32px}
header .inner{max-width:1080px;margin:0 auto}
header h1{margin:0 0 6px;font-size:27px;letter-spacing:-.2px}
header .sub{opacity:.9;font-size:14px}
h2{font-size:19px;margin:40px 0 6px;padding-bottom:7px;border-bottom:2px solid var(--line)}
h3{font-size:15.5px;margin:26px 0 4px}
p{margin:9px 0}.lead{color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:14px;margin:22px 0 8px}
.tile{background:var(--surface);border:1px solid var(--line);border-left:3px solid var(--s0);
 border-radius:9px;padding:14px 16px}
.tl{font-size:11.5px;text-transform:uppercase;letter-spacing:.55px;color:var(--muted)}
.tv{font-size:25px;font-weight:650;margin:3px 0;letter-spacing:-.5px}
.ts{font-size:12.5px;color:var(--muted);line-height:1.45}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:16px 0}
.chart{width:100%%;height:auto;display:block;overflow:visible}
.grid{stroke:var(--line);stroke-width:1}.axis{stroke:var(--line);stroke-width:1.5}
.tick{fill:var(--muted);font-size:11px}.axlabel{fill:var(--muted);font-size:11.5px;font-weight:600}
.dlab{fill:var(--ink);font-size:11.5px;font-weight:650}
.cap{stroke:var(--ink);stroke-width:1.4;opacity:.55}
%s
.mk{cursor:pointer}.mk:hover rect{opacity:.82}
.mk:focus{outline:2px solid var(--brand);outline-offset:2px}
.legend{display:flex;gap:18px;flex-wrap:wrap;margin:2px 0 10px;font-size:12.5px;color:var(--muted)}
.lg{display:inline-flex;align-items:center;gap:7px}
.lg i{width:11px;height:11px;border-radius:3px;display:inline-block}
.tw{overflow-x:auto;margin:12px 0}
table{border-collapse:collapse;width:100%%;font-size:13.2px;min-width:560px}
caption{caption-side:top;text-align:left;color:var(--muted);font-size:12.5px;padding-bottom:7px}
th,td{padding:8px 11px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{background:var(--brand-bg);color:var(--brand-strong);font-size:11.5px;
 text-transform:uppercase;letter-spacing:.4px}
:root[data-theme=dark] th{color:var(--brand)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) th{color:var(--brand)}}
td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:var(--brand-bg)}
.good{color:var(--good);font-weight:650}.bad{color:var(--bad);font-weight:650}
code{background:var(--brand-bg);padding:1px 5px;border-radius:4px;font-size:12.6px}
.eq{background:var(--brand-bg);border-radius:8px;padding:12px 16px;margin:12px 0;
 font-family:ui-monospace,Consolas,monospace;font-size:13px;overflow-x:auto}
.note{background:var(--warn-bg);border-left:3px solid var(--warn);padding:12px 15px;
 border-radius:0 8px 8px 0;margin:14px 0;font-size:13.4px}
.note b{color:var(--warn)}
ul,ol{margin:8px 0;padding-left:22px}li{margin:5px 0}
#tt{position:fixed;pointer-events:none;opacity:0;transition:opacity .1s;
 background:var(--ink);color:var(--bg);padding:7px 10px;border-radius:6px;
 font-size:12.2px;white-space:pre;z-index:9;box-shadow:0 4px 14px rgba(0,0,0,.22)}
footer{color:var(--muted);font-size:12.3px;border-top:1px solid var(--line);
 margin-top:44px;padding-top:16px}
@media print{header{background:var(--brand)}.card,.chart{break-inside:avoid}}
""" % (B.BG, B.SURFACE, B.INK, B.MUTED, B.LINE, B.BRAND, B.BRAND_STRONG, B.BRAND_BG,
       B.GOOD, B.BAD, B.WARN, B.WARN_BG,
       "".join("--s%d:%s;" % (i, L[i]) for i in range(6)), dark, dark,
       "\n".join("rect.s%d,circle.s%d,.lg i.s%d{fill:var(--s%d);background:var(--s%d)}"
                 % (i, i, i, i, i) for i in range(6)))

    js = """
(function(){var tt=document.getElementById('tt');
 function show(e,t){tt.textContent=t;tt.style.opacity=1;move(e);}
 function move(e){var x=(e.clientX||0)+14,y=(e.clientY||0)+14;var r=tt.getBoundingClientRect();
  if(x+r.width>innerWidth-8)x=innerWidth-r.width-8;
  if(y+r.height>innerHeight-8)y=(e.clientY||0)-r.height-12;
  tt.style.left=x+'px';tt.style.top=y+'px';}
 function hide(){tt.style.opacity=0;}
 document.querySelectorAll('.mk').forEach(function(g){var t=g.getAttribute('data-t');
  g.addEventListener('mouseenter',function(e){show(e,t);});
  g.addEventListener('mousemove',move);g.addEventListener('mouseleave',hide);
  g.addEventListener('focus',function(){var b=g.getBoundingClientRect();
   show({clientX:b.left+b.width/2,clientY:b.top},t);});
  g.addEventListener('blur',hide);});})();
"""

    body = """<div id=tt></div>
<header><div class=inner>
<h1>Slide 4 &mdash; how every number was built</h1>
<div class=sub>%s &middot; %s kWp system &middot; network tariff %s &middot;
solar %s c/kWh &middot; year 1 from the operation start</div>
</div></header>
<div class=wrap>

<p class=lead>Slide 4 compares what this tenant pays buying retail from the grid against
what they pay inside the embedded network. Nothing on it is typed in: the consumption
comes from the synthesised site profile, the solar allocation from the modelled
half-hourly dispatch, and every unit rate from the site's own cost stack. This page shows
each of those derivations, and reconciles the published slide to the new one.</p>

<div class=tiles>%s</div>

<div class=note><b>The benefit is %s a year.</b> The published deck showed %s. The bridge
below attributes the whole move; the single largest cause is the site grid rate rising
from %s c/kWh to %s c/kWh, because capacity and network charges are now spread over a
much smaller residual import.</div>

<h2>1. Where the consumption comes from</h2>
<p>The tenant's load is one column of the synthesised site profile &mdash; %s MWh a year
against the site's %s MWh, a <b>%.1f%%</b> share. That profile is built from metered
interval data for each tenancy, extrapolated to a common 12-month window; its own basis
document covers how.</p>
<p>The profile is then advanced by <b>%d days</b> (%d whole weeks) so that year 1 begins at
the operation start. Whole weeks preserve the day-of-week alignment exactly, which matters
because weekday and weekend load differ sharply and the peak window is weekday-only.</p>

<h2>2. Peak and off-peak</h2>
<p>Peak is <b>%s</b>; every other half hour is off-peak. The split is computed interval by
interval on the tenant's own load, not by applying a ratio.</p>
%s

<h2>3. How the solar allocation works</h2>
<p>The tenant is allocated a share of the site's renewable output <b>in each 30-minute
interval</b>, pro-rata their share of site consumption in that same interval:</p>
<div class=eq>share<sub>t</sub>&nbsp;=&nbsp;tenant load<sub>t</sub> &divide; site load<sub>t</sub><br>
tenant solar<sub>t</sub>&nbsp;=&nbsp;(site load<sub>t</sub> &minus; site grid import<sub>t</sub>) &times; share<sub>t</sub><br>
tenant grid<sub>t</sub>&nbsp;=&nbsp;tenant load<sub>t</sub> &minus; tenant solar<sub>t</sub></div>
<p>Doing this per interval rather than on annual totals matters: a tenant whose load peaks
at midday receives more of the solar than one who runs overnight, even on identical annual
consumption. Over the year this tenant receives <b>%s</b> from solar and battery
(<b>%.0f%%</b> of its consumption) and buys the remaining <b>%s</b> from the grid.</p>
%s
<div class=note>The battery is inside this figure. Solar that charges the battery and is
discharged against load later counts as renewable delivered, because the allocation is
built from <code>site load &minus; grid import</code> &mdash; whatever the grid did not
supply, the system did. Round-trip losses are borne before this point, so the tenant is
allocated only the energy that actually arrived.</div>

<h2>4. The site's unit rates</h2>
<p>Inside the network the tenant pays the site's own cost of grid electricity. Each
component of the site's bill is divided by the site's residual grid import to give a
c/kWh rate, and the tenant pays those rates on its allocated grid share.</p>
%s
<div class=note><b>Why these rates are higher than the published deck.</b> Network and
Reserve Capacity are largely <i>capacity</i> charges &mdash; they do not fall in
proportion to energy. With %s MWh of the site's load now met by solar and battery, the
residual import is small, so those fixed costs divide across fewer kilowatt-hours and the
per-kWh rate rises. Reserve Capacity moves from %s c/kWh to <b>%s c/kWh</b> for that
reason. It is arithmetically correct and it is what an embedded network operator actually
recovers, but it is the main reason the benefit fell.</div>

<h2>5. What the tenant pays</h2>
%s

<h2>6. The solar price</h2>
<p>The PPA is quoted at <b>%s c/kWh</b> in %s dollars. Prices escalate between the quote
date and the day the system energises, so the rate actually charged in year 1 is higher:</p>
<div class=eq>%s c &times; (CPI %s &rarr; %s) &times; (1 + forward rate)<sup>4/12</sup>
&nbsp;=&nbsp;<b>%s c/kWh</b></div>
<p>The historical leg uses actual Perth All Groups CPI; only the months beyond the last
published quarter use a forecast rate.</p>

<h2>7. From the published slide to this one</h2>
<p>Four things changed. Each row below re-prices only what that change touches, so the
move is fully attributable rather than a net difference.</p>
<div class=card>%s</div>
%s
%s

<h2>Assumptions and limitations</h2>
<div class=note><ul>
<li><b>Daily supply charges are excluded</b> from both sides, as in the published deck.
The comparison is on energy and capacity charges only.</li>
<li><b>Retail rates are the published deck's</b> &mdash; on-peak %s c, off-peak %s c
&mdash; unchanged except GreenPower, restated to %s c/kWh ex-GST from %s c inc GST.</li>
<li><b>The allocation assumes pro-rata by consumption.</b> A different allocation rule
(by demand, by floor area, by contracted share) would move energy between tenants and
change every number on the right-hand column.</li>
<li><b>Year 1 falls in a financial year with no vendored network price list</b>, so
network rates are escalated from the last published list rather than taken from it.</li>
<li><b>One tenant, one year.</b> This is a year-1 comparison; it does not project how the
gap moves as retail and network prices escalate at different rates.</li>
</ul></div>

<footer>Generated from %s &middot; tenant %s &middot; template %s &middot;
solar %s c/kWh &middot; tariff %s.</footer>
</div>""" % (
        esc(inp["tenant"].replace("_kwh", "").replace("_", " ").title()),
        num(d["total_kwp"], 0), esc(d["tariff"]), num(e["solar_c"], 2),
        tile_html,
        money(d["benefit_aud"]), money(pub["benefit_aud"]),
        num(pub["site_rate_c"], 2), num(e["total_c"], 2),
        num(r["annual_kwh"] / 1000, 1), num(d["site_annual_kwh"] / 1000, 0),
        d["tenant_share_pct"],
        inp["shift_days"], inp["shift_days"] // 7,
        esc(inp["peak_window"]), t_retail,
        kwh(e["solar_kwh"]), e["solar_pct"], kwh(e["grid_kwh"]), t_worked,
        t_rates,
        num(d["site_renewable_kwh"] / 1000, 0),
        num(pub["components_c"].get("Reserve Capacity"), 2),
        num(dict(e["lines"])["Reserve Capacity"], 2),
        t_embed,
        num(pub["solar_c"], 2), esc("June 2025"),
        num(pub["solar_c"], 2), "98.49", "103.31", num(e["solar_c"], 2),
        t_bridge, ch_bridge, alt_html,
        num(r["on_peak_c"], 2), num(r["off_peak_c"], 2),
        num(r["greenpower_c"], 4), num(inp["greenpower_c_inc_gst"], 4),
        esc(Path(inp["components_csv"]).parent.name), esc(inp["tenant"]),
        esc(inp["template"]), num(e["solar_c"], 2), esc(d["tariff"]))

    if fragment:
        return "\n".join(["<title>%s</title>" % esc(title or "Slide 4 basis"),
                          "<style>%s</style>" % css, body,
                          "<script>%s</script>" % js])
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Slide 4 &mdash; basis of preparation</title>"
            "<style>%s</style></head><body>%s<script>%s</script></body></html>"
            % (css, body, js))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--workings", type=Path, required=True)
    p.add_argument("--alt", type=Path, default=None)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--fragment", action="store_true")
    p.add_argument("--artifact-title", default=None)
    a = p.parse_args(argv)
    d = json.loads(a.workings.read_text(encoding="utf-8"))
    alt = json.loads(a.alt.read_text(encoding="utf-8")) if a.alt else None
    a.out.parent.mkdir(parents=True, exist_ok=True)
    a.out.write_text(build(d, alt, a.fragment, a.artifact_title), encoding="utf-8")
    print("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
