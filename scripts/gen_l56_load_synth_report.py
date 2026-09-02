"""Render the portfolio load-synthesis report as one standalone HTML file.

Pure renderer, per the repo's compute/render split: every figure quoted as text
comes from ``results.json``; the component CSV is re-read only for the dense
per-interval chart series. No external assets, no CDN, no plotly, no jinja --
inline SVG and inline CSS, so the file survives being emailed around.

Colour comes only from :mod:`wem_solar_bess_optimiser.branding`. No tenant or
site name appears in this file: the portfolio title and every component label
are read from ``results.json``, which the compute script fills from the
gitignored ``scripts/l56_components.json``.

    python scripts/gen_l56_load_synth_report.py \\
        --results outputs/<run>/results.json \\
        --components outputs/<run>/components_30min.csv \\
        --out outputs/<run>/L56_portfolio_load_report.html
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wem_solar_bess_optimiser import branding as B  # noqa: E402
from _svg_charts import (  # noqa: E402
    esc, legend, line_chart, nice_ticks, num, pct, stacked_area_chart,
    stacked_chart_n, table,
)

PROV = [("actual", "Metered in window", "pa"),
        ("actual_shifted", "Metered, calendar-shifted", "pb"),
        ("extrapolated", "Synthesised", "pc")]
MONTH_ABBR = ["Jan", "Feb", "Mar", "Apr", "May", "Jun",
              "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]


def mwh(x, dp=1):
    return num(x, dp)


def kw(x, dp=0):
    return num(x, dp)


def sens_name(sens: dict, key: str, labels: dict) -> str:
    """Readable name for a sensitivity variant, derived from its own weights."""
    if key == "lynch_flat":
        return "Flat - no seasonal scaling"
    w = sens[key].get("weights") or {}
    parts = [(labels.get(k, k).split(" (")[0], v) for k, v in
             sorted(w.items(), key=lambda kv: -kv[1])]
    if key == "central":
        return "Central (" + ", ".join("%s %.0f%%" % (nm, 100 * v) for nm, v in parts) + ")"
    if len(parts) == 1:
        return parts[0][0] + " only"
    return ", ".join("%s %.0f%%" % (nm, 100 * v) for nm, v in parts)


def build(res: dict, comp_csv: Path, fragment: bool = False,
          prev: dict | None = None) -> str:
    m = res["meta"]
    comps = {c["key"]: c for c in res["components"]}
    KEYS = [c["key"] for c in res["components"]]
    SERIES_CLS = {k: "s%d" % i for i, k in enumerate(KEYS)}
    labels = {k: comps[k]["label"] for k in KEYS}
    lynch_key = m.get("lynch_key", KEYS[-2])
    n_comp = len(KEYS)
    site_title = m.get("portfolio_title") or "Portfolio"
    site_meta = m.get("portfolio_meta") or ""
    window_end_shown = str(
        pd.Timestamp(m["window_end_exclusive"]) - pd.Timedelta(days=1))[:10]
    sens_order = ["central", "lynch_peer_only", "lynch_donor_only", "lynch_flat"]

    df = pd.read_csv(comp_csv, parse_dates=["timestamp"])
    df["date"] = df["timestamp"].dt.date

    # ---- tiles ------------------------------------------------------------
    split = m["energy_split_mwh"]
    bench = m.get("benchmark")
    tiles = [
        ("Annual energy", "%s MWh" % mwh(m["annual_mwh"]),
         "sum of %d metered components over %s intervals"
         % (n_comp, num(m["interval_count"], 0))),
        ("Portfolio peak", "%s kW" % kw(m["peak_kw"]),
         "at %s &middot; the components peak separately at %s kW combined"
         % (esc(str(m["peak_timestamp"])[:16]),
            kw(sum(comps[k]["peak_kw"] for k in KEYS)))),
        ("Load factor", pct(m["load_factor_pct"]),
         "mean &divide; peak &mdash; a flat, well-utilised portfolio"),
        ("Metered energy", pct(m["metered_pct_energy"]),
         "%s%% read in-window, %s%% read then calendar-shifted, %s%% synthesised"
         % (num(100 * split["actual"] / m["annual_mwh"], 0),
            num(100 * split["actual_shifted"] / m["annual_mwh"], 0),
            num(m["extrapolated_pct_energy"], 0))),
    ]
    tile_html = "".join(
        '<div class=tile><div class=tl>%s</div><div class=tv>%s</div>'
        '<div class=ts>%s</div></div>' % (esc(t), v, s) for t, v, s in tiles)

    # ---- 1. monthly stacked ----------------------------------------------
    months = res["monthly"]
    mlabels = [r["label"] for r in months]
    mseries = [(labels[k], [r[k] / 1000.0 for r in months], SERIES_CLS[k]) for k in KEYS]
    mtotal = [r["total_kwh"] / 1000.0 for r in months]
    myt, mtop = nice_ticks(max(mtotal) * 1.08)
    sens = res["sensitivity"]
    lo_v = [min(sens[v]["lynch_monthly_mwh"][int(r["month"][5:7]) - 1] for v in sens)
            for r in months]
    hi_v = [max(sens[v]["lynch_monthly_mwh"][int(r["month"][5:7]) - 1] for v in sens)
            for r in months]
    caps = [(mtotal[i] - (sens["central"]["lynch_monthly_mwh"][int(months[i]["month"][5:7]) - 1] - lo_v[i]),
             mtotal[i] + (hi_v[i] - sens["central"]["lynch_monthly_mwh"][int(months[i]["month"][5:7]) - 1]))
            for i in range(len(months))]
    ch_monthly = stacked_chart_n(mlabels, mseries, mtop, myt, "", "MWh",
                                 yunit="MWh", w=980, h=340, caps=caps)

    # ---- 2. annual daily energy by provenance ----------------------------
    dlabels = [str(d)[5:] for d in res["daily_dates"]]
    dseries = [(name, [v / 1000.0 for v in res["daily_split_kwh"][key]], cls)
               for key, name, cls in PROV]
    dmax = max(v / 1000.0 for v in res["daily_total_kwh"])
    dyt, dtop = nice_ticks(dmax * 1.05)
    ch_daily = stacked_area_chart(dlabels, dseries, dtop, dyt, "", "MWh per day",
                                  yunit="MWh", w=980, h=320, xtick_every=30,
                                  tip_cols=26, agg="mean")

    # ---- 3. average day, summer vs winter --------------------------------
    hlabels = ["%02d:%02d" % (i // 2, 30 * (i % 2)) for i in range(48)]
    avg = res["avg_day"]
    ymax_day = max(sum(avg[s][k][i] for k in KEYS)
                   for s in ("summer", "winter") for i in range(48))
    ayt, atop = nice_ticks(ymax_day * 1.06)
    ch_day = {}
    for season in ("summer", "winter"):
        ch_day[season] = stacked_area_chart(
            hlabels, [(labels[k], avg[season][k], SERIES_CLS[k]) for k in KEYS],
            atop, ayt, "", "kW", yunit="kW", w=470, h=290, xtick_every=8,
            tip_cols=12, agg="mean")

    # ---- 4. peak week -----------------------------------------------------
    pw = res["peak_week"]
    pwt, pwtop = nice_ticks(max(pw["total_kw"]) * 1.06)
    shade = []
    run = None
    for i, f in enumerate(pw["extrapolated_frac"]):
        if f >= 0.5 and run is None:
            run = i
        elif f < 0.5 and run is not None:
            shade.append((run, i, "shade"))
            run = None
    if run is not None:
        shade.append((run, len(pw["extrapolated_frac"]) - 1, "shade"))
    ch_week = line_chart(
        pw["labels"],
        [("Portfolio", pw["total_kw"], "s5")]
        + [(labels[k], pw["series"][k], SERIES_CLS[k]) for k in KEYS],
        pwtop, pwt, "", "kW", kw, markers=False, tip_cols=14, xtick_every=24,
        shade_spans=shade, w=980, h=310, end_labels=False)

    # ---- 5. load duration curve ------------------------------------------
    ldc_x = [str(round(100.0 * i / 360, 1)) + "%" for i in range(361)]
    ldc_series = [(sens_name(sens, v, labels), sens[v]["ldc_kw"], "s%d" % i)
                  for i, v in enumerate(sens_order)]
    lyt, ltop = nice_ticks(max(max(s[1]) for s in ldc_series) * 1.05)
    ch_ldc = line_chart(ldc_x, ldc_series, ltop, lyt, "% of the year at or above",
                        "kW", kw, markers=False, tip_cols=12, xtick_every=36,
                        w=980, h=310, end_labels=False)

    # ---- 6. provenance share by component --------------------------------
    pshare = [(name, [100.0 * comps[k]["energy_split_kwh"][key]
                      / max(comps[k]["annual_kwh"], 1e-9) for k in KEYS], cls)
              for key, name, cls in PROV]
    ch_share = stacked_chart_n([labels[k] for k in KEYS], pshare, 100,
                               [0, 25, 50, 75, 100], "", "% of that component's energy",
                               yunit="%", fmt=lambda v: num(v, 0), w=980, h=300,
                               show_total=False)

    # ---- 7. seasonal index ------------------------------------------------
    idx_series = [(labels[k], comps[k]["seasonal_index"], SERIES_CLS[k]) for k in KEYS]
    imax = max(max(s[1]) for s in idx_series)
    iyt, itop = nice_ticks(imax * 1.05)
    ch_index = line_chart(MONTH_ABBR, idx_series + [("Flat reference", [1.0] * 12, "ref")],
                          itop, iyt, "", "index (day-weighted mean = 1.0)",
                          lambda v: num(v, 2), w=980, h=310, end_labels=False)

    # ---- 8. Lynch sensitivity --------------------------------------------
    lyn_series = [(sens_name(sens, v, labels), sens[v]["lynch_monthly_mwh"], "s%d" % i)
                  for i, v in enumerate(sens_order)]
    lymax = max(max(s[1]) for s in lyn_series)
    lyyt, lytop = nice_ticks(lymax * 1.08)
    ch_lynch = line_chart(MONTH_ABBR, lyn_series, lytop, lyyt, "", "MWh",
                          lambda v: num(v, 1), w=980, h=300, end_labels=False)

    # ---- tables -----------------------------------------------------------
    t_comp = table(
        ["Component", "Annual MWh", "Peak kW", "LF %", "Actual d", "Synth d",
         "Metered %", "Method"],
        [[esc(comps[k]["label"]), mwh(comps[k]["annual_kwh"] / 1000),
          kw(comps[k]["peak_kw"]), num(comps[k]["load_factor_pct"], 1),
          num(comps[k]["actual_days"], 0), num(comps[k]["extrapolated_days"], 0),
          num(100 * (comps[k]["energy_split_kwh"]["actual"]
                     + comps[k]["energy_split_kwh"]["actual_shifted"])
              / max(comps[k]["annual_kwh"], 1e-9), 0),
          esc(comps[k]["method"])] for k in KEYS]
        + [["<b>Portfolio</b>", "<b>%s</b>" % mwh(m["annual_mwh"]),
            "<b>%s</b>" % kw(m["peak_kw"]), "<b>%s</b>" % num(m["load_factor_pct"], 1),
            "&mdash;", "&mdash;", "<b>%s</b>" % num(m["metered_pct_energy"], 0),
            "coincident sum of the components"]],
        right_from=1,
        caption="Peak kW are non-coincident: the components peak at different times, "
                "so the portfolio peak is well below their sum.")

    t_levels = table(
        ["Component"] + ["%s (n)" % t.title() for t in
                         ("weekday", "saturday", "sunday", "holiday")],
        [[esc(comps[k]["label"])] +
         ["%s <span class=dim>(%s)</span>"
          % (num(lf["factor"], 3),
             "%d" % lf["n_days"] if lf["n_days"]
             else "none seen &rarr; %s" % esc(lf["resolved_from"]))
          for lf in (comps[k]["level_factors"][t] for t in
                     ("weekday", "saturday", "sunday", "holiday"))]
         for k in KEYS],
        caption="Daily energy relative to a weekday, learned per component. "
                "n = observed days behind each factor.")

    t_index = table(
        ["Component"] + MONTH_ABBR,
        [[esc(comps[k]["label"])] +
         ['<span class="src-%s">%s</span>' % (comps[k]["seasonal_index_source"][i],
                                              num(comps[k]["seasonal_index"][i], 2))
          for i in range(12)] for k in KEYS],
        caption="Seasonal index by month. Bold = the component's own metered months; "
                "italic = a part-month blended with the donor by observed fraction; "
                "plain = borrowed from the donor and level-matched.")

    t_excl = table(
        ["Period", "Meter", "Account", "Days", "Observed kWh", "kWh/day", "Why excluded"],
        [[esc("%s to %s" % (e["first"], e["last"])), esc(e["site_identifier"]),
          esc(str(e.get("account_name", e["account_prefix"]))[:34]),
          num(e.get("observed_days") or 0, 0),
          num(e.get("observed_kwh") or 0, 0),
          num(e.get("kwh_per_day") or 0, 0), esc(e["reason"])]
         for e in res["excluded_periods"]],
        caption="Metered and measured, then deliberately left out of every component.")

    mk = res["maker"]
    hourly_src = "basis_totals_kwh" not in mk
    if hourly_src:
        t_maker = table(
            ["Property", "Value"],
            [["Source file", esc(mk["source_file"])],
             ["SHA-256", "<code>%s</code>" % esc(mk["source_sha256"][:16] + "...")],
             ["Sheet and columns", "%s &middot; <code>%s</code>, <code>%s</code>"
              % (esc(mk["sheet"]), esc(mk["timestamp_col"]), esc(mk["value_col"]))],
             ["Source rows", "%s rows at %d-minute resolution"
              % (num(mk["source_rows"], 0), mk["source_interval_minutes"])],
             ["Source period", "%s to %s (CY%s)"
              % (str(mk["observed_first"])[:10], str(mk["observed_last"])[:10],
                 mk["source_year"])],
             ["Expansion to 30 minutes", esc(mk["expansion"])],
             ["Calendar rule", esc(str(mk["calendar_map_rule"]).replace("_", " "))],
             ["Source energy", "%s MWh" % num(mk["observed_kwh"] / 1000, 1)],
             ["Peak", "%s kW" % kw(mk["peak_kw"])]],
            right_from=1,
            caption="This component comes from a supplied profile rather than from "
                    "metering, so it has no export channel and no net-versus-gross "
                    "choice to make.")
    else:
        t_maker = table(
        ["Basis", "CY%s kWh" % mk["year"], "Note"],
        [["Gross import (E1)", num(mk["basis_totals_kwh"]["gross"], 0),
          "all grid import; ignores the site's own export"],
         ["Net (E1 &minus; B1) &mdash; <b>used</b>" if m["maker_basis"] == "net"
          else "Net (E1 &minus; B1)", num(mk["basis_totals_kwh"]["net"], 0),
          "house convention; goes negative in %s intervals (%s%% of the year)"
          % (num(mk["negative_net_intervals"], 0),
             num(100 * mk["negative_net_intervals"] / mk["intervals"], 1))],
         ["Net, clipped at zero", num(mk["basis_totals_kwh"]["net_clipped"], 0),
          "within %s%% of gross &mdash; almost all export lands in intervals that "
          "were already net-negative"
          % num(100 * abs(mk["basis_totals_kwh"]["net_clipped"]
                          / mk["basis_totals_kwh"]["gross"] - 1), 2)]],
            caption="The Maker carries behind-the-meter PV: %s export intervals, "
                    "peak export %s kW." % (num(mk["export_intervals"], 0),
                                            kw(mk["peak_export_kw"])))

    t_sens = table(
        ["Lynch seasonal basis", "Lynch MWh", "Portfolio MWh", "Peak kW", "LF %"],
        [[esc(sens_name(sens, v, labels)) + (" &mdash; as built" if v == "central" else ""),
          mwh(sens[v]["lynch_mwh"]), mwh(sens[v]["annual_mwh"]),
          kw(sens[v]["peak_kw"]), num(sens[v]["load_factor_pct"], 1)]
         for v in sens_order],
        caption="Lynch rests on 17 metered days, so its seasonal shape is assumed, "
                "not measured. This is the band that assumption spans.")

    if hourly_src:
        maker_heading = "The off-site component &mdash; where it comes from"
        maker_intro = (
            "<p>This component is not metered data. It is a supplied profile carrying "
            "load the earlier metering never saw, so there is no export channel and no "
            "net-versus-gross decision to make.</p>")
        maker_note = (
            "<div class=note><b>Two things about it shape the rest of this profile.</b> "
            "It arrives <b>hourly</b> and is expanded to 30 minutes by halving each hour "
            "and repeating it &mdash; energy exact, but flat within the hour, so the peak "
            "shown is an hourly average and any battery modelled against it sees a "
            "smoother load than reality. And it has <b>no weekly structure</b>: daily "
            "totals follow a production cycle that drifts against the calendar week, so "
            "day-of-week alignment would carry no information. It is therefore mapped by "
            "calendar date, which preserves the season exactly and uses every source day "
            "once, with a single discontinuity in the production cycle at 1 January.</div>")
    else:
        maker_heading = "The Maker &mdash; which series, and why it matters"
        maker_intro = (
            "<p>The Maker's site already carries rooftop PV, so its meter records a "
            "<i>net grid position</i>, not a load. Three readings of the same year are "
            "available:</p>")
        maker_note = (
            "<div class=note><b>This profile uses the <i>%s</i> series.</b> Net import "
            "understates the site's underlying demand by whatever its own PV generates "
            "and consumes on site, which the meter cannot see. The aggregate never goes "
            "negative, so no clipping was applied and none is hidden.</div>"
            % esc(str(m.get("maker_basis", "net")).replace("_", "-")))

    _cm = mk["calendar_map"]
    if _cm.get("rule") == "calendar_date":
        cal_text = (
            "The component has a complete year, so it needs no extrapolation &mdash; only "
            "mapping onto these dates. Each target takes the <b>same month and day</b> of "
            "CY%s. Over this window that is a clean bijection: <b>%d of %d</b> source days "
            "used exactly once, none dropped and none reused, so the mapped energy equals "
            "the source total identically. Day-of-week is deliberately <i>not</i> "
            "preserved: the source rests Monday and Tuesday, and carrying a Tuesday rest "
            "day onto this estate would be worse than carrying none. The single seam falls "
            "at %s, inside a genuine end-of-year shutdown, so the cut is invisible in the "
            "delivered profile."
            % (mk.get("source_year", "?"), _cm.get("source_days_used", 0),
               _cm.get("target_days", 0),
               esc(", ".join(_cm.get("seam_dates", [])) or "no seam")))
        pv_caveat = (
            "<li><b>The off-site component is a supplied profile, not metering.</b> It is a "
            "third party's synthesis on a CY%s base carrying new load, so it is labelled "
            "<code>actual_shifted</code> for provenance but is not measured data in the way "
            "the four tenancy meters are.</li>" % mk.get("source_year", "?"))
    else:
        cal_text = (
            "The Maker has a complete metered year, so it needs no extrapolation &mdash; "
            "only mapping onto these dates. Each target date steps back in whole 52-week "
            "blocks until it lands inside the metered year, preserving day-of-week for "
            "<b>%d of %d</b> days and drifting the season by at most three."
            % (_cm.get("dow_preserved", 0), _cm.get("target_days", 0)))
        pv_caveat = ("<li><b>The Maker column is net of its existing PV</b> and understates "
                     "gross demand.</li>")

    _mkc = next(c for c in res["components"] if c["key"] == "maker_kwh")
    mk_sat = num(_mkc["level_factors"]["saturday"]["factor"], 3)
    mk_sun = num(_mkc["level_factors"]["sunday"]["factor"], 3)

    change_html = ""
    if prev is not None:
        pc = {c["key"]: c for c in prev["components"]}
        rows = []
        for c in res["components"]:
            if c["key"] not in pc:
                continue
            a = pc[c["key"]]["annual_kwh"] / 1000.0
            b = c["annual_kwh"] / 1000.0
            rows.append([esc(c["label"]), num(a, 1), num(b, 1),
                         '<span class="%s">%s%%</span>'
                         % ("warnish" if abs(b / a - 1) > 0.04 else "dim",
                            num(100 * (b / a - 1), 1))])
        rows.append(["<b>Site</b>", "<b>%s</b>" % num(prev["meta"]["annual_mwh"], 1),
                     "<b>%s</b>" % num(m["annual_mwh"], 1),
                     "<b>%s%%</b>" % num(100 * (m["annual_mwh"]
                                                / prev["meta"]["annual_mwh"] - 1), 1)])
        t_change = table(["Component", "Previous MWh", "This run MWh", "Change"], rows,
                         caption="Every component moved, not only the one whose source "
                                 "changed.")
        pmk = next(c for c in prev["components"] if c["key"] == "maker_kwh")
        cmk = next(c for c in res["components"] if c["key"] == "maker_kwh")
        t_donor = table(
            ["Month", "Previous donor", "This donor", "Change"],
            [[MONTH_ABBR[i], num(pmk["seasonal_index"][i], 3),
              num(cmk["seasonal_index"][i], 3),
              '<span class="%s">%s%%</span>'
              % ("warnish" if abs(cmk["seasonal_index"][i]
                                  / pmk["seasonal_index"][i] - 1) > 0.1 else "dim",
                 num(100 * (cmk["seasonal_index"][i] / pmk["seasonal_index"][i] - 1), 1))]
             for i in range(12)],
            caption="The donor's own monthly index, before and after the swap.")
        change_html = """
<h2>What the source change did</h2>
<p>The off-site component's data source was replaced. Its own energy moved most, but
<b>every</b> component moved &mdash; because that component is also the seasonal-index
donor for the months no tenancy on the estate has ever metered.</p>
%s
<div class=note><b>September, October and November are the exposed months.</b> Nothing on
the estate has ever metered them, so all four tenancies take their level for those months
from the donor. When the donor changed, those months moved with it, which is why tenancies
whose own metering did not change still show a different annual total.</div>
%s""" % (t_change, t_donor)

    bench_html = ""
    if bench:
        bench_html = table(
            ["Profile", "Annual MWh", "Peak kW", "LF %", "Basis"],
            [[esc(bench["file"]), mwh(bench["annual_mwh"]), kw(bench["peak_kw"]),
              num(bench["load_factor_pct"], 1), "prior estimate, CY2025"],
             ["<b>This profile</b>", "<b>%s</b>" % mwh(m["annual_mwh"]),
              "<b>%s</b>" % kw(m["peak_kw"]), "<b>%s</b>" % num(m["load_factor_pct"], 1),
              "actualised, %s to %s" % (str(m["window_start"])[:10],
                                        window_end_shown)],
             ["Change", "%s%%" % num(bench["delta_mwh_pct"], 1),
              "%s%%" % num(bench["delta_peak_pct"], 1),
              num(m["load_factor_pct"] - bench["load_factor_pct"], 1), "&mdash;"]],
            caption="What replacing the estimate with metered data changes.")

    hol = m["holidays_in_window"]
    t_hol = table(["Date", "Holiday"], [[esc(d), esc(n)] for d, n in sorted(hol.items())],
                  right_from=2,
                  caption="Treated as a fourth day-type, learned per component.")

    # ---- CSS / JS ---------------------------------------------------------
    L = B.CHART_SERIES
    D = B.CHART_SERIES_DARK
    dark_vars = ("--bg:#0B1120; --surface:#111A2C; --ink:#E2E8F0; --muted:#94A3B8;"
                 "--line:#26334D; --brand:#2DD4BF; --brand-strong:#134E4A;"
                 "--brand-bg:#0C2B29; --good:#34D399; --warn:#FBBF24; --warn-bg:#33240A;"
                 + "".join("--s%d:%s;" % (i, D[i]) for i in range(6))
                 + "--pa:%s; --pb:%s; --pc:%s;" % (D[0], D[1], D[2]))
    css = """
:root {
  --bg:%s; --surface:%s; --ink:%s; --muted:%s; --line:%s;
  --brand:%s; --brand-strong:%s; --brand-bg:%s;
  --good:%s; --warn:%s; --warn-bg:%s;
  %s
  --pa:%s; --pb:%s; --pc:%s;
  color-scheme: light;
}
@media (prefers-color-scheme: dark) { :root:not([data-theme=light]) { %s color-scheme: dark; } }
:root[data-theme=dark] { %s color-scheme: dark; }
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
h4{font-size:13.5px;margin:0 0 6px;color:var(--muted);font-weight:600}
p{margin:9px 0} .lead{color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:14px;margin:22px 0 8px}
.tile{background:var(--surface);border:1px solid var(--line);border-left:3px solid var(--s0);
  border-radius:9px;padding:14px 16px}
.tl{font-size:11.5px;text-transform:uppercase;letter-spacing:.55px;color:var(--muted)}
.tv{font-size:25px;font-weight:650;margin:3px 0;letter-spacing:-.5px}
.ts{font-size:12.5px;color:var(--muted);line-height:1.45}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;
  padding:18px 20px;margin:16px 0}
.chart{width:100%%;height:auto;display:block;overflow:visible}
.grid{stroke:var(--line);stroke-width:1}
.axis{stroke:var(--line);stroke-width:1.5}
.tick{fill:var(--muted);font-size:11px}
.axlabel{fill:var(--muted);font-size:11.5px;font-weight:600}
.dlab{fill:var(--ink);font-size:11.5px;font-weight:650}
.cap{stroke:var(--ink);stroke-width:1.4;opacity:.55}
%s
path.ar{stroke:var(--surface);stroke-width:.6}
path.ar.pc{opacity:.55}
path.ln{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
path.ln.ref{stroke:var(--muted);stroke-width:1.4;stroke-dasharray:4 4}
circle.pt{stroke:var(--surface);stroke-width:2}
rect.shade{fill:var(--warn-bg)}
.mk{cursor:pointer} .mk:hover rect{opacity:.82}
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
@media (prefers-color-scheme: dark){ :root:not([data-theme=light]) th{color:var(--brand)} }
td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:var(--brand-bg)}
.dim{color:var(--muted);font-size:11.5px}
.warnish{color:var(--warn);font-weight:650}
.src-own{font-weight:700}
.src-mix{font-style:italic}
.src-brw{color:var(--muted)}
.src-fit{color:var(--muted);font-style:italic}
.half{flex:1 1 380px;min-width:320px}
.row{display:flex;gap:22px;flex-wrap:wrap}
.note{background:var(--warn-bg);border-left:3px solid var(--warn);padding:12px 15px;
  border-radius:0 8px 8px 0;margin:14px 0;font-size:13.4px}
.note b{color:var(--warn)}
ul{margin:8px 0;padding-left:20px} li{margin:4px 0}
#tt{position:fixed;pointer-events:none;opacity:0;transition:opacity .1s;
  background:var(--ink);color:var(--bg);padding:7px 10px;border-radius:6px;
  font-size:12.2px;white-space:pre;z-index:9;box-shadow:0 4px 14px rgba(0,0,0,.22)}
footer{color:var(--muted);font-size:12.3px;border-top:1px solid var(--line);
  margin-top:44px;padding-top:16px}
@media print{header{background:var(--brand)} .card{break-inside:avoid} .chart{break-inside:avoid}}
""" % (B.BG, B.SURFACE, B.INK, B.MUTED, B.LINE, B.BRAND, B.BRAND_STRONG, B.BRAND_BG,
       B.GOOD, B.WARN, B.WARN_BG,
       "".join("--s%d:%s;" % (i, L[i]) for i in range(6)),
       L[0], L[1], L[2], dark_vars, dark_vars,
       "\n".join(
           "rect.s%d,circle.s%d,path.ar.s%d,.lg i.s%d{fill:var(--s%d);background:var(--s%d)}\n"
           "path.ln.s%d{stroke:var(--s%d)}" % (i, i, i, i, i, i, i, i) for i in range(6))
       + "\n" + "\n".join(
           "rect.%s,path.ar.%s,.lg i.%s{fill:var(--%s);background:var(--%s)}"
           % (c, c, c, c, c) for c in ("pa", "pb", "pc")))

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

    comp_legend = legend([(labels[k], SERIES_CLS[k]) for k in KEYS])
    prov_legend = legend([(name, cls) for _k, name, cls in PROV])
    sens_legend = legend([(sens_name(sens, v, labels), "s%d" % i)
                          for i, v in enumerate(sens_order)])

    lyn = comps[lynch_key]
    body = """<div id=tt></div>
<header><div class=inner>
<h1>Portfolio load profile &mdash; basis of preparation</h1>
<div class=sub>%s &middot; %s &middot; %s to %s &middot; 30-minute, AWST</div>
</div></header>
<div class=wrap>

<p class=lead>%d separately metered loads, none of which spans a full year on its own,
combined into one 30-minute profile the sizer can run on. This page shows the aggregate,
the sum of its parts, and &mdash; just as importantly &mdash; which parts are measured and
which are inferred.</p>

<div class=tiles>%s</div>

<div class=note><b>Read this first.</b> Only <b>%s%%</b> of the delivered energy was metered
inside the window itself. Another <b>%s%%</b> is The Maker's real metered year mapped onto
these dates, and <b>%s%%</b> is synthesised from each component's own shapes and seasonal
behaviour. The largest single tenant, %s, rests on <b>%d metered days</b>. Treat the annual
energy as sound and the month-by-month shape as indicative.</div>

<h2>The aggregate, and where it comes from</h2>
<p>Daily energy across the year, split by how each kilowatt-hour was arrived at. The
metered band grows from mid-December as tenants come on-meter; the first quarter of the
window is entirely inferred for everything except The Maker.</p>
<div class=card>%s%s</div>

<h2>Sum of the parts</h2>
<p>Monthly energy by component. Whiskers span the four Lynch seasonal treatments in the
sensitivity section &mdash; they are the honest width of the estimate, and they are widest
in the months furthest from Lynch's single metered fortnight.</p>
<div class=card>%s%s</div>

<h2>The shape of a day</h2>
<p>Average weekday, stacked by component, on a shared vertical scale. %s dominates the
daytime; %s runs flat around the clock, which is what a cold store looks like.</p>
<div class=card>
<div class=row>
<div class=half><h4>Summer (Dec&ndash;Feb)</h4>%s</div>
<div class=half><h4>Winter (Jun&ndash;Aug)</h4>%s</div>
</div>%s</div>

<h2>The peak week</h2>
<p>The Monday&ndash;Sunday week containing the portfolio peak of <b>%s kW</b>. Shaded spans
are intervals where more than half the energy is synthesised.</p>
<div class=card>%s%s</div>

<h2>Load duration</h2>
<p>How many hours a year the portfolio sits at or above each level, under all four Lynch
treatments. The curves separate in the middle of the range, not at the peak &mdash; the
Lynch assumption moves energy, not maximum demand.</p>
<div class=card>%s%s</div>

<h2>How much of each component is real</h2>
<div class=card>%s%s</div>
%s

<h2>Seasonal behaviour</h2>
<p>The monthly index each component was given. Bold months in the table are the component's
own metered evidence; the rest are borrowed from The Maker &mdash; the only source in this
dataset that has ever metered a September, October or November at all &mdash; and rescaled
to match the component's own level over the months they share.</p>
<div class=card>%s%s</div>
%s

<h2>Day types</h2>
<p>Each component was allowed its own weekend and public-holiday behaviour, because they
differ enormously &mdash; and not always in the direction you would guess. Lynch barely
notices the weekend. The off-site component runs its <b>weekend harder than its weekdays</b>
(Saturday %s, Sunday %s of a weekday), because its rest days are Monday and Tuesday: it
keeps a five-on/two-off cycle that is locked to the week but phased away from it.</p>
%s
%s

<h2>Lynch &mdash; the load that carries the uncertainty</h2>
<p>%s took occupancy on 15 July 2026, leaving <b>%d metered days</b>, all mid-winter, for a
tenant that accounts for <b>%s MWh</b> a year. Its seasonal shape cannot be measured from
that, only assumed. Four assumptions are carried through the whole build:</p>
<div class=card>%s%s</div>
%s
<div class=note>The spread between the flattest and steepest treatment is
<b>%s MWh</b> (%s%% of the portfolio) in annual energy but only <b>%s kW</b> in peak demand.
A decision that turns on annual energy should be tested across this band; one that turns on
peak demand is largely insensitive to it.</div>

<h2>What was left out</h2>
<p>Three metered periods in the source workbooks belong to a landlord or a previous
occupier rather than to the tenant whose steady-state load we are modelling. They are
measured here and excluded from every component.</p>
%s

<h2>%s</h2>
%s
%s
%s

%s

%s
<h2>Method</h2>
<h3>1. Normalising the sources</h3>
<p>The four Lot 56 meters arrive at mixed resolution &mdash; whole months at 30 minutes
where the rest of the meter is 15, and the common-services meter at 5 &mdash; so everything
is summed into 30-minute interval-start bins. That is exact rather than approximate: 5, 15
and 30 all divide 30, and every timestamp is already aligned to the grid. Empty bins are
kept as gaps, never filled with zero, so "this meter was not ours yet" is never recorded as
"we metered nothing".</p>

<h3>2. Day shapes and day types</h3>
<p>Each component contributes normalised intraday shapes &mdash; shares of that day's
energy &mdash; per season and day type, plus a level for each day type relative to a
weekday. Where a component has too few days of a given type, the shape falls back to a
broader pool and the fallback is recorded rather than hidden.</p>

<h3>3. Seasonal index</h3>
<p>Built from non-holiday, non-shutdown weekdays only, weighted to the natural 5/1/1 week
mix so a partial month is not mistaken for a seasonal effect. Public holidays are removed
by name and multi-day plant closures by threshold, because both are calendar rather than
weather. A month observed across only part of itself contributes in proportion to how much
of it was seen &mdash; which is what keeps a tenancy whose late December is genuinely busy
from being overwritten by a donor's Christmas shutdown, and a meter whose December really
is a shutdown from being scrubbed clean of it.</p>

<h3>4. The off-site component's calendar</h3>
<p>%s</p>

<h3>5. Assumptions and limitations</h3>
<div class=note><ul>
<li><b>Day shapes are season-invariant by construction.</b> Each component's intraday
profile is held fixed and only its daily level moves with the season. A load whose
<i>shape</i> changes between summer and winter is not represented.</li>
<li><b>Nothing at Lot 56 has ever metered September, October or November.</b> Those months
rest entirely on The Maker, level-matched. They are the least supported months in the year
for every component except The Maker itself.</li>
<li><b>Lynch is 17 days.</b> See the section above.</li>
<li><b>The Maker is a different site</b> with a different operating calendar. It is used as
a seasonal donor because it is the only complete year available, not because it is a close
analogue.</li>
%s
<li><b>Public holiday dates are the published WA list</b> and should be re-checked against
the gazette before this profile is relied on for a different year.</li>
</ul></div>

<h2>Output files</h2>
<ul>
<li><code>components_30min.csv</code> &mdash; one row per 30-minute interval:
<code>timestamp</code> (ISO-8601, +08:00 AWST), one kWh column per component,
<code>total_kwh</code>, the three provenance buckets
(<code>actual_kwh</code>, <code>actual_shifted_kwh</code>, <code>extrapolated_kwh</code>,
which sum to the total), <code>extrapolated_pct</code>, and a <code>*_src</code> token per
component naming the shape cell and index source behind every synthesised value.</li>
<li><code>l56_portfolio_load.csv</code> &mdash; the sizer input:
<code>Interval_Start,kWh</code>, 30-minute, timezone-naive, %s rows.</li>
<li><code>results.json</code> &mdash; every figure quoted on this page.</li>
</ul>
<div class=note><b>On <code>extrapolated_pct</code>:</b> it is a per-row ratio. The annual
figure is energy-weighted (<b>%s%%</b>) and is not the average of that column.</div>

<footer>Generated %s from %s &middot; %s intervals &middot; %s to %s AWST.
Interval data is metered; everything labelled synthesised is modelled and carries the
limitations set out above.</footer>
</div>""" % (
        esc(site_title), esc(site_meta), str(m["window_start"])[:10],
        window_end_shown, n_comp,
        tile_html,
        num(100 * split["actual"] / m["annual_mwh"], 0),
        num(100 * split["actual_shifted"] / m["annual_mwh"], 0),
        num(m["extrapolated_pct_energy"], 0),
        esc(lyn["label"]), lyn["actual_days"],
        prov_legend, ch_daily,
        comp_legend, ch_monthly,
        esc(labels["maker_kwh"]), esc(labels["lynch_kwh"]),
        ch_day["summer"], ch_day["winter"], comp_legend,
        kw(m["peak_kw"]), comp_legend, ch_week,
        sens_legend, ch_ldc,
        prov_legend, ch_share, t_comp,
        comp_legend, ch_index, t_index,
        mk_sat, mk_sun,
        t_levels, t_hol,
        esc(lyn["label"]), lyn["actual_days"], mwh(lyn["annual_kwh"] / 1000),
        sens_legend, ch_lynch, t_sens,
        mwh(max(sens[v]["annual_mwh"] for v in sens)
            - min(sens[v]["annual_mwh"] for v in sens)),
        num(100 * (max(sens[v]["annual_mwh"] for v in sens)
                   - min(sens[v]["annual_mwh"] for v in sens)) / m["annual_mwh"], 1),
        kw(max(sens[v]["peak_kw"] for v in sens) - min(sens[v]["peak_kw"] for v in sens)),
        t_excl,
        maker_heading, maker_intro, t_maker, maker_note,
        change_html,
        bench_html,
        cal_text, pv_caveat,
        num(m["interval_count"], 0),
        num(m["extrapolated_pct_energy"], 1),
        esc(str(m["generated_at"])[:16]), esc(Path(m["inputs_dir"]).name),
        num(m["interval_count"], 0), str(m["window_start"])[:10],
        window_end_shown)

    if fragment:
        # Artifact hosting supplies <!doctype>, <html>, <head> and <body>; the
        # page contributes only its own title, styles, content and script.
        return ("<title>%s</title>\n<style>%s</style>\n%s\n<script>%s</script>"
                % (esc(m.get("artifact_title") or site_title), css, body, js))
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Portfolio load profile &mdash; %s</title>"
            "<style>%s</style></head><body>%s<script>%s</script></body></html>"
            % (esc(site_title), css, body, js))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", required=True, type=Path)
    p.add_argument("--components", required=True, type=Path)
    p.add_argument("--out", required=True, type=Path)
    p.add_argument("--fragment", action="store_true",
                   help="emit title+style+body only, for Artifact hosting, which "
                        "supplies the document wrapper itself")
    p.add_argument("--previous-results", type=Path, default=None,
                   help="an earlier results.json, to show what the source swap changed")
    p.add_argument("--artifact-title", default=None,
                   help="short gallery name used in --fragment mode")
    a = p.parse_args(argv)
    res = json.loads(a.results.read_text(encoding="utf-8"))
    if a.artifact_title:
        res["meta"]["artifact_title"] = a.artifact_title
    a.out.parent.mkdir(parents=True, exist_ok=True)
    prev = (json.loads(a.previous_results.read_text(encoding="utf-8"))
            if a.previous_results else None)
    a.out.write_text(build(res, a.components, a.fragment, prev), encoding="utf-8")
    print("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
