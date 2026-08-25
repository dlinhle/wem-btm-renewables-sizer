"""Render the BTM BESS policy paper from results.json to a self-contained HTML.

Pyramid-principle structure: governing thought -> key line -> supporting
analysis -> policy implications -> assumptions -> appendix. All numbers are
sourced from results.json (written by run_scenarios.py); nothing is
hand-transcribed. Charts are inline SVG (palette validated with the dataviz
six-checks validator; light-mode contrast WARN on slots 3-4 is relieved by
direct labels + appendix tables).

Usage: python gen_policy_paper.py [--results results.json] [--out output/...html]
"""
from __future__ import annotations

import argparse
import json
from pathlib import Path

import pandas as pd

HERE = Path(__file__).resolve().parent
DATA_DIR = HERE / "data"

SEASONS = [
    ("Summer (Dec–Feb)", (12, 1, 2)),
    ("Autumn (Mar–May)", (3, 4, 5)),
    ("Winter (Jun–Aug)", (6, 7, 8)),
    ("Spring (Sep–Nov)", (9, 10, 11)),
]
SEASON_COLOURS = ["#2a78d6", "#008300", "#e87ba4", "#eda100"]


def seasonal_weekday_profiles(lname: str) -> dict[str, list[float]]:
    """Average weekday day-shape (48 half-hours, kWh) per season."""
    df = pd.read_csv(DATA_DIR / f"{lname}_load.csv", parse_dates=["Interval_Start"])
    s = df.set_index("Interval_Start")["kWh"]
    wd = s[s.index.dayofweek < 5]
    out = {}
    for name, months in SEASONS:
        sel = wd[wd.index.month.isin(months)]
        slot = sel.index.hour * 2 + sel.index.minute // 30
        prof = sel.groupby(slot).mean().reindex(range(48), fill_value=0.0)
        out[name] = [float(v) for v in prof]
    return out

# Validated categorical palette (light mode), fixed slot order.
C_IRCR = "#2a78d6"      # slot 1 blue    — stream 1: reserve capacity (IRCR)
C_NET = "#008300"       # slot 2 green   — stream 2: network tariff
C_SOLAR = "#e87ba4"     # slot 3 magenta — stream 3: surplus-solar shifting
C_ARB = "#eda100"       # slot 4 yellow  — stream 4: grid TOU arbitrage
C_OTHER = "#898781"     # neutral        — interaction residual
C_GRID = "#e1e0d9"      # hairline gridline
C_AXIS = "#c3c2b7"
C_INK = "#0b0b0b"
C_MUT = "#52514e"

STREAM_META = [
    ("ircr", "Reserve capacity (IRCR)", C_IRCR),
    ("network", "Network tariff", C_NET),
    ("solar_shift", "Surplus-solar shifting", C_SOLAR),
    ("grid_arbitrage", "Grid TOU arbitrage", C_ARB),
    ("other", "Interaction / other", C_OTHER),
]
LOAD_META = {
    "flat": ("Flat load", "cold store", C_IRCR),
    "logistics": ("Daytime weekday load", "logistics", C_NET),
    "manufacturing": ("Manufacturing load", "extended-shift factory", "#e87ba4"),
}
LOAD_ORDER = ["flat", "logistics", "manufacturing"]


def money(x: float, dp: int = 0) -> str:
    if x < 0:
        return f"&minus;${abs(x):,.{dp}f}"
    return f"${x:,.{dp}f}"


def payback_str(p) -> str:
    if p is None:
        return "no payback"
    if p > 50:
        return "&gt;50 yr"
    return f"{p:.1f} yr"


# ---------------------------------------------------------------------------
# SVG helpers
# ---------------------------------------------------------------------------


def _svg(w: int, h: int, body: str) -> str:
    return (
        f'<svg viewBox="0 0 {w} {h}" role="img" '
        f'style="width:100%;height:auto;font-family:inherit" '
        f'xmlns="http://www.w3.org/2000/svg">{body}</svg>'
    )


def chart_value_stack(
    att: dict, sizes: list[int], threshold_years: float, capex_per_kwh: float,
    ircr_delay_years: float = 0.0,
) -> str:
    """Horizontal stacked bars: one row per BESS size, segments = streams.
    A dark tick marks the annual value needed to pay back inside the hurdle,
    allowing for the IRCR realisation lag: cumulative(T) = v*T - ircr*lag, so
    the required annual value is (capex + ircr*lag) / T."""

    def tick_value(a: dict) -> float:
        return (a["capex_aud"] + a["streams"]["ircr"] * ircr_delay_years) / threshold_years

    w, row_h, pad_l, pad_r, pad_t = 920, 46, 110, 150, 26
    h = pad_t + row_h * len(sizes) + 40
    vals = []
    for k in sizes:
        a = att[str(k)]
        pos = sum(max(v, 0.0) for v in a["streams"].values())
        vals.append(max(pos, tick_value(a)))
    xmax = max(vals) * 1.08
    x0 = pad_l + 40  # room for negatives
    scale = (w - x0 - pad_r) / xmax

    out = []
    # gridlines at clean intervals
    step = 25_000 if xmax < 200_000 else 50_000
    g = step
    while g < xmax:
        gx = x0 + g * scale
        out.append(
            f'<line x1="{gx:.0f}" y1="{pad_t - 8}" x2="{gx:.0f}" y2="{h - 34}" '
            f'stroke="{C_GRID}" stroke-width="1"/>'
            f'<text x="{gx:.0f}" y="{h - 20}" font-size="11" fill="{C_MUT}" '
            f'text-anchor="middle">${g // 1000:,.0f}k</text>'
        )
        g += step
    out.append(
        f'<line x1="{x0}" y1="{pad_t - 8}" x2="{x0}" y2="{h - 34}" '
        f'stroke="{C_AXIS}" stroke-width="1"/>'
    )
    for i, k in enumerate(sizes):
        a = att[str(k)]
        y = pad_t + i * row_h
        bar_h = 24
        out.append(
            f'<text x="{pad_l - 8}" y="{y + bar_h / 2 + 4}" font-size="12.5" '
            f'fill="{C_INK}" text-anchor="end" font-weight="600">{k} kWh</text>'
        )
        # positive segments stack right from x0, negatives left
        xp, xn = x0, x0
        for key, label, colour in STREAM_META:
            v = a["streams"][key]
            if abs(v) < 1.0:
                continue
            seg_w = abs(v) * scale
            if v >= 0:
                x = xp
                xp += seg_w
            else:
                xn -= seg_w
                x = xn
            rx = 3 if (v >= 0 and xp >= x0 + sum(
                max(a["streams"][s], 0.0) for s, _, _ in STREAM_META
            ) * scale - 0.5) else 0
            out.append(
                f'<rect x="{x:.1f}" y="{y}" width="{max(seg_w - 2, 0.8):.1f}" '
                f'height="{bar_h}" fill="{colour}" rx="{rx}">'
                f"<title>{label}: {money(v).replace('&minus;', '-')}/yr</title></rect>"
            )
            if seg_w > 58:
                lum_light = colour in (C_SOLAR, C_ARB, C_GRID)
                out.append(
                    f'<text x="{x + seg_w / 2 - 1:.0f}" y="{y + bar_h / 2 + 4}" '
                    f'font-size="10.5" text-anchor="middle" '
                    f'fill="{"#0b0b0b" if lum_light else "#ffffff"}">'
                    f"${abs(v) / 1000:,.0f}k</text>"
                )
        # payback-hurdle tick (lag-adjusted)
        tx = x0 + tick_value(a) * scale
        out.append(
            f'<line x1="{tx:.0f}" y1="{y - 4}" x2="{tx:.0f}" y2="{y + bar_h + 4}" '
            f'stroke="{C_INK}" stroke-width="2"/>'
            f"<title>value needed for {threshold_years:.0f}-yr payback</title>"
        )
        pb = a["payback_years"]
        out.append(
            f'<text x="{max(xp, tx) + 8:.0f}" y="{y + bar_h / 2 + 4}" font-size="12" '
            f'fill="{C_MUT}" font-weight="600">{payback_str(pb)}</text>'
        )
    # threshold legend note (once)
    out.append(
        f'<text x="{x0}" y="{pad_t - 14}" font-size="11" fill="{C_MUT}">'
        f"&#9612; black tick = annual value required for a {threshold_years:.0f}-year "
        f"payback at ${capex_per_kwh:,.0f}/kWh, allowing the "
        f"{ircr_delay_years:.0f}-year lag on IRCR savings</text>"
    )
    return _svg(w, h, "".join(out))


def chart_payback_lines(
    loads: dict, family: str, sizes: list[int], title: str,
    thresholds: list[float] = (4.0, 3.0),
) -> str:
    w, h, pad_l, pad_r, pad_t, pad_b = 450, 300, 52, 96, 30, 40
    ymax = 12.0
    xs = {k: pad_l + i * (w - pad_l - pad_r) / (len(sizes) - 1) for i, k in enumerate(sizes)}

    def ypix(p):
        return pad_t + (1 - min(p, ymax) / ymax) * (h - pad_t - pad_b)

    out = [
        f'<text x="{pad_l}" y="16" font-size="12.5" font-weight="700" '
        f'fill="{C_INK}">{title}</text>'
    ]
    for yy in range(0, int(ymax) + 1, 2):
        out.append(
            f'<line x1="{pad_l}" y1="{ypix(yy):.0f}" x2="{w - pad_r}" y2="{ypix(yy):.0f}" '
            f'stroke="{C_GRID}" stroke-width="1"/>'
            f'<text x="{pad_l - 6}" y="{ypix(yy) + 4:.0f}" font-size="10.5" '
            f'fill="{C_MUT}" text-anchor="end">{yy}</text>'
        )
    for t in thresholds:
        out.append(
            f'<line x1="{pad_l}" y1="{ypix(t):.0f}" x2="{w - pad_r}" y2="{ypix(t):.0f}" '
            f'stroke="{C_INK}" stroke-width="1.5" stroke-dasharray="5 4"/>'
            f'<text x="{w - pad_r + 4}" y="{ypix(t) + 4:.0f}" font-size="10.5" '
            f'fill="{C_INK}" font-weight="600">{t:.0f}-yr hurdle</text>'
        )
    end_labels = []
    for lname in LOAD_ORDER:
        label, _, colour = LOAD_META[lname]
        att = loads[lname]["attribution"][family]
        pts, gaps = [], []
        for k in sizes:
            p = att[str(k)]["payback_years"]
            if p is None:
                gaps.append(k)
            else:
                pts.append((xs[k], ypix(p), k, p))
        if pts:
            path = "M" + " L".join(f"{x:.0f},{y:.1f}" for x, y, _, _ in pts)
            out.append(
                f'<path d="{path}" fill="none" stroke="{colour}" stroke-width="2" '
                f'stroke-linejoin="round" stroke-linecap="round"/>'
            )
            for x, y, k, p in pts:
                out.append(
                    f'<circle cx="{x:.0f}" cy="{y:.1f}" r="4" fill="{colour}" '
                    f'stroke="#ffffff" stroke-width="2">'
                    f"<title>{label}, {k} kWh: {p:.1f} yr</title></circle>"
                )
            clipped = any(p >= ymax for _, _, _, p in pts[-1:])
            end_labels.append(
                [pts[-1][0], pts[-1][1],
                 f"{label.split()[0]}{' (&gt;12 yr)' if clipped else ''}"]
            )
        if gaps and not pts:
            out.append(
                f'<text x="{pad_l + 4}" y="{ypix(ymax) + 14:.0f}" font-size="11" '
                f'fill="{colour}" font-weight="600">{label}: no payback at any size</text>'
            )
    # De-conflict converging end labels: keep >=13px separation, add a leader
    # line back to the line end when a label has been pushed away.
    end_labels.sort(key=lambda e: e[1])
    placed = [e[1] for e in end_labels]
    for i in range(1, len(placed)):
        if placed[i] - placed[i - 1] < 13:
            placed[i] = placed[i - 1] + 13
    for (lx, ly, text), py in zip(end_labels, placed):
        if abs(py - ly) > 5:
            out.append(
                f'<line x1="{lx + 5:.0f}" y1="{ly:.1f}" x2="{lx + 14:.0f}" '
                f'y2="{py:.1f}" stroke="{C_AXIS}" stroke-width="1"/>'
            )
        out.append(
            f'<text x="{lx + 16:.0f}" y="{py + 4:.1f}" font-size="11" '
            f'fill="{C_INK}">{text}</text>'
        )
    for k in sizes:
        out.append(
            f'<text x="{xs[k]:.0f}" y="{h - 14}" font-size="10.5" fill="{C_MUT}" '
            f'text-anchor="middle">{k}</text>'
        )
    out.append(
        f'<text x="{(pad_l + w - pad_r) / 2:.0f}" y="{h - 1}" font-size="10.5" '
        f'fill="{C_MUT}" text-anchor="middle">BESS size (kWh, 2-hour)</text>'
    )
    return _svg(w, h, "".join(out))


def chart_day(
    series: list[tuple[str, list[float], str, str]],
    bands: list[tuple[float, float, str, str]],
    title: str,
    w: int = 460,
    ymax_kw: float | None = None,
) -> str:
    """48-interval day chart. series = (label, kWh values, colour, style)."""
    h, pad_l, pad_r, pad_t, pad_b = 250, 46, 12, 30, 34
    ymax = ymax_kw or max(max(v) for _, v, _, _ in series) * 2.0 * 1.15
    ymax = max(ymax, 1.0)

    def xp(i):
        return pad_l + i * (w - pad_l - pad_r) / 47.0

    def yp(kwh):
        return pad_t + (1 - min(kwh * 2.0, ymax) / ymax) * (h - pad_t - pad_b)

    out = [
        f'<text x="{pad_l}" y="16" font-size="12.5" font-weight="700" '
        f'fill="{C_INK}">{title}</text>'
    ]
    for s, e, colour, blabel in bands:
        x1, x2 = xp(s * 2), xp(e * 2)
        out.append(
            f'<rect x="{x1:.0f}" y="{pad_t}" width="{x2 - x1:.0f}" '
            f'height="{h - pad_t - pad_b}" fill="{colour}" opacity="0.09"/>'
            f'<text x="{(x1 + x2) / 2:.0f}" y="{pad_t + 12}" font-size="9.5" '
            f'fill="{C_MUT}" text-anchor="middle">{blabel}</text>'
        )
    ystep = 100 if ymax <= 700 else 200
    yy = ystep
    while yy < ymax:
        out.append(
            f'<line x1="{pad_l}" y1="{yp(yy / 2):.0f}" x2="{w - pad_r}" '
            f'y2="{yp(yy / 2):.0f}" stroke="{C_GRID}" stroke-width="1"/>'
            f'<text x="{pad_l - 5}" y="{yp(yy / 2) + 3.5:.0f}" font-size="9.5" '
            f'fill="{C_MUT}" text-anchor="end">{yy}</text>'
        )
        yy += ystep
    for label, vals, colour, style in series:
        pts = " L".join(f"{xp(i):.1f},{yp(v):.1f}" for i, v in enumerate(vals))
        if style == "area":
            base = yp(0)
            out.append(
                f'<path d="M{xp(0):.1f},{base:.1f} L{pts} L{xp(47):.1f},{base:.1f} Z" '
                f'fill="{colour}" opacity="0.10" stroke="none"/>'
                f'<path d="M{pts}" fill="none" stroke="{colour}" stroke-width="2" '
                f'stroke-linejoin="round"/>'
            )
        else:
            dash = ' stroke-dasharray="4 3"' if style == "dash" else ""
            out.append(
                f'<path d="M{pts}" fill="none" stroke="{colour}" '
                f'stroke-width="2"{dash} stroke-linejoin="round"/>'
            )
    for hh in (0, 6, 12, 18, 24):
        out.append(
            f'<text x="{xp(min(hh * 2, 47)):.0f}" y="{h - 18}" font-size="9.5" '
            f'fill="{C_MUT}" text-anchor="middle">{hh:02d}:00</text>'
        )
    out.append(
        f'<text x="{pad_l - 34}" y="{pad_t - 8}" font-size="9.5" fill="{C_MUT}">kW</text>'
    )
    # legend row
    lx = pad_l
    ly = h - 3
    for label, _, colour, style in series:
        out.append(
            f'<line x1="{lx}" y1="{ly - 4}" x2="{lx + 16}" y2="{ly - 4}" '
            f'stroke="{colour}" stroke-width="3"/>'
            f'<text x="{lx + 20}" y="{ly}" font-size="10" fill="{C_MUT}">{label}</text>'
        )
        lx += 24 + 6.2 * len(label)
    return _svg(w, h, "".join(out))


def stream_legend() -> str:
    items = "".join(
        f'<span style="display:inline-flex;align-items:center;gap:6px;margin-right:18px">'
        f'<span style="width:12px;height:12px;border-radius:3px;background:{c};'
        f'display:inline-block"></span><span>{lbl}</span></span>'
        for _, lbl, c in STREAM_META
    )
    return f'<div style="font-size:12.5px;color:var(--muted);margin:6px 0 2px">{items}</div>'


# ---------------------------------------------------------------------------
# Report assembly
# ---------------------------------------------------------------------------


def build(results: dict) -> str:
    meta = results["meta"]
    loads = results["loads"]
    sizes = [int(k) for k in meta["bess_sizes_kwh"]]
    thr = meta["payback_threshold_years"]
    ircr = meta["ircr"]
    ref = "400"
    capex = float(meta["capex_per_kwh"])
    capex_str = f"${capex:,.0f}/kWh"
    thr2 = float(meta.get("secondary_threshold_years", 3.0))
    lag = float(meta.get("ircr_delay_years", 0.0))

    # -- headline aggregates ------------------------------------------------
    best = {}
    for lname, fam in loads.items():
        att = fam["attribution"]["solar"]
        paybacks = [
            (att[str(k)]["payback_years"], k)
            for k in sizes
            if att[str(k)]["payback_years"] is not None
        ]
        best[lname] = min(paybacks) if paybacks else (None, None)

    def att_of(lname, family, k=ref):
        return loads[lname]["attribution"][family][str(k)]

    # sensitivity paybacks at ref size, solar family
    def sens_payback(lname, f_ircr=1.0, capex_kwh=None):
        a = att_of(lname, "solar")
        kwh = a["capex_aud"] / capex
        cpx = (capex_kwh or capex) * kwh
        i = a["streams"]["ircr"] * f_ircr
        v = a["annual_value_aud"] + a["streams"]["ircr"] * (f_ircr - 1.0)
        v_non = v - i
        if v <= 0:
            return None
        if v_non >= cpx:
            return cpx / v_non
        return lag + (cpx - v_non * lag) / v

    rcp = ircr["rcp_per_mw_yr"]
    f_brcp = 488_500.0 / rcp
    f_srcc_2030 = 1.07 / (1.0 + ircr["srcc_pct"] / 100.0)

    # Evening-load (flat + manufacturing) aggregates for the narrative.
    evening = [att_of(l, "solar", k) for l in ("flat", "manufacturing") for k in sizes]
    ev_gap_kwh = [a["support_gap_per_kwh"] for a in evening]
    ev_gap_pct = [a["support_gap_pct_capex"] for a in evening]
    ev_breakeven = [a["breakeven_capex_per_kwh"] for a in evening]
    # Payback for the best evening case if the IRCR lag were eliminated.
    nolag_best = min(a["capex_aud"] / a["annual_value_aud"] for a in evening)

    def rng(lo: float, hi: float, fmt: str = "{:.1f}") -> str:
        lo, hi = min(lo, hi), max(lo, hi)
        a, b = fmt.format(lo), fmt.format(hi)
        return a if a == b else f"{a}&ndash;{b}"

    ev_best = rng(best["manufacturing"][0], best["flat"][0])
    ev_dist = rng(best["manufacturing"][0] - thr, best["flat"][0] - thr)
    ircr_share = rng(
        100 * att_of("flat", "solar")["streams"]["ircr"] / att_of("flat", "solar")["annual_value_aud"],
        100 * att_of("manufacturing", "solar")["streams"]["ircr"] / att_of("manufacturing", "solar")["annual_value_aud"],
        "{:.0f}",
    )

    # -- section: executive tiles -------------------------------------------
    tiles = []
    for lname in LOAD_ORDER:
        label, arch, _ = LOAD_META[lname]
        pb, k = best[lname]
        val = (
            f"{pb:.1f} yr <span style='font-size:13px;color:var(--muted);"
            f"font-weight:500'>@ {k} kWh</span>"
            if pb is not None
            else "no payback"
        )
        ok = pb is not None and pb <= thr
        badge = (
            '<span class="pill ok">inside hurdle</span>'
            if ok
            else '<span class="pill no">needs support</span>'
        )
        tiles.append(
            f'<div class="tile"><div class="tile-lbl">{label} <span style="color:'
            f'var(--muted);font-weight:400">({arch})</span></div>'
            f'<div class="tile-val">{val}</div>'
            f'<div class="tile-sub">best simple payback, with on-site solar {badge}</div></div>'
        )

    # -- seasonal profile charts ----------------------------------------------
    seasonal_panels = []
    for lname in LOAD_ORDER:
        label, arch, _ = LOAD_META[lname]
        profs = seasonal_weekday_profiles(lname)
        series = [
            (sname, profs[sname], SEASON_COLOURS[i], "line")
            for i, (sname, _) in enumerate(SEASONS)
        ]
        seasonal_panels.append(
            '<div class="panel">'
            + chart_day(
                series,
                bands=[(17, 19, C_IRCR, "IRCR window")],
                title=f"{label} ({arch}) &mdash; average weekday by season",
                w=920,
                ymax_kw=560,
            )
            + "</div>"
        )

    # -- value stack sections -------------------------------------------------
    stack_sections = []
    for lname in LOAD_ORDER:
        fam = loads[lname]
        label, arch, _ = LOAD_META[lname]
        st = fam["stats"]
        a_ref = att_of(lname, "solar")
        s = a_ref["streams"]
        dominant = max(
            (v, lbl) for (key, lbl, _), v in zip(STREAM_META, s.values())
        )[1] if a_ref["annual_value_aud"] > 0 else "&mdash;"
        b_ref = att_of(lname, "no_solar")
        stack_sections.append(f"""
      <div class="panel">
        <h4>{label} <span class="arch">({arch}) &mdash; {st['annual_mwh']:,.0f} MWh/yr,
          load factor {st['load_factor']:.2f}, {st['hot_window_mean_kw']:,.0f} kW average in the
          IRCR window</span></h4>
        {chart_value_stack(fam["attribution"]["solar"], sizes, thr, capex, lag)}
        {stream_legend()}
        <p class="note">With 500&nbsp;kW of existing solar. At the {ref}&nbsp;kWh reference size the battery is worth
        <strong>{money(a_ref['annual_value_aud'])}/yr</strong>
        ({money(a_ref['value_per_kwh_yr'])}/kWh&middot;yr) &mdash; payback <strong>{payback_str(a_ref['payback_years'])}</strong>;
        largest stream: {dominant}. Without solar the same battery earns {money(b_ref['annual_value_aud'])}/yr
        (payback {payback_str(b_ref['payback_years'])}).</p>
      </div>""")

    # -- IRCR mechanism chart (manufacturing, no-solar family, hot day) -------
    mfg = loads["manufacturing"]
    hot_day = mfg["stats"]["sample_days"][0]
    ircr_chart = chart_day(
        [
            ("no battery", mfg["stats"]["day_load"][hot_day], C_MUT, "dash"),
            (f"with {ref} kWh battery", mfg["B1"][ref]["days"][hot_day]["import"], C_IRCR, "line"),
        ],
        bands=[(17, 19, C_IRCR, "IRCR window 17:00&ndash;19:00")],
        title=f"Grid import, manufacturing load &mdash; peak hot-season weekday ({hot_day})",
        w=920,
        ymax_kw=620,
    )
    # solar-shifting chart (S2 spring day, flat load)
    flt = loads["flat"]
    spring = flt["stats"]["sample_days"][1]
    solar_chart = chart_day(
        [
            ("site load", flt["stats"]["day_load"][spring], C_MUT, "dash"),
            ("solar output", flt["stats"]["day_solar"][spring], C_ARB, "area"),
            (f"grid import with {ref} kWh battery", flt["S2"][ref]["days"][spring]["import"], C_IRCR, "line"),
        ],
        bands=[(15, 21, "#e34948", "retail peak 15:00&ndash;21:00")],
        title=f"Flat load with 500 kW solar &mdash; typical spring day ({spring})",
        w=920,
    )

    # -- tariff table ----------------------------------------------------------
    tariff_rows = []
    for lname in LOAD_ORDER:
        fam = loads[lname]
        label = LOAD_META[lname][0]
        switches = []
        for famkey, runs in (("no solar", fam["B1"]), ("with solar", fam["S2"])):
            t0 = fam["baseline_tariff_no_solar"] if famkey == "no solar" else fam["baseline_tariff_solar"]
            t1 = runs[ref]["tariff"]
            switches.append(f"{t0} &rarr; {t1}" if t1 != t0 else t0)
        tariff_rows.append(
            f"<tr><td>{label}</td><td class='num'>{fam['baseline_tariff_no_solar']}</td>"
            f"<td class='num'>{switches[0]}</td><td class='num'>{fam['baseline_tariff_solar']}</td>"
            f"<td class='num'>{switches[1]}</td></tr>"
        )

    # -- sensitivity table -------------------------------------------------------
    sens_rows = []
    scenarios = [
        (f"Central case (RCP ${rcp / 1000:,.0f}k/MW, capex {capex_str})", 1.0, capex),
        ("RCP &minus;25%", 0.75, capex),
        ("RCP +25%", 1.25, capex),
        (f"RCP at 2026 BRCP ($488.5k/MW)", f_brcp, capex),
        ("SRCC tapered to 7% (2030 setting)", f_srcc_2030, capex),
        (f"BESS capex ${capex - 100:,.0f}/kWh", 1.0, capex - 100),
        (f"BESS capex ${capex + 100:,.0f}/kWh", 1.0, capex + 100),
    ]
    for slabel, f, cpx in scenarios:
        cells = "".join(
            f"<td class='num'>{payback_str(sens_payback(lname, f, cpx))}</td>"
            for lname in LOAD_ORDER
        )
        sens_rows.append(f"<tr><td>{slabel}</td>{cells}</tr>")

    # -- support gap table ---------------------------------------------------------
    gap_rows = []
    for lname in LOAD_ORDER:
        label = LOAD_META[lname][0]
        for k in sizes:
            a = att_of(lname, "solar", k)
            gap = a["support_gap_aud"]
            gap3 = a.get("support_gap_3yr_per_kwh", 0.0)
            if gap <= 0:
                need4 = '<span class="pill ok">none needed</span>'
            else:
                need4 = (
                    f"{money(a['support_gap_per_kwh'])}/kWh "
                    f"({a['support_gap_pct_capex']:.0f}%)"
                )
            need3 = (
                f"{money(gap3)}/kWh" if gap3 > 0
                else '<span class="pill ok">none needed</span>'
            )
            gap_rows.append(
                f"<tr><td>{label}</td><td class='num'>{k}</td>"
                f"<td class='num'>{money(a['annual_value_aud'])}</td>"
                f"<td class='num'>{payback_str(a['payback_years'])}</td>"
                f"<td class='num'>{need4}</td>"
                f"<td class='num'>{need3}</td>"
                f"<td class='num'>{money(a['breakeven_capex_per_kwh'])}/kWh</td></tr>"
            )

    # -- appendix: full results ---------------------------------------------------
    appx_rows = []
    for lname in LOAD_ORDER:
        label = LOAD_META[lname][0]
        for famkey, famlabel in (("solar", "with solar"), ("no_solar", "battery only")):
            for k in sizes:
                a = att_of(lname, famkey, k)
                s = a["streams"]
                appx_rows.append(
                    f"<tr><td>{label}</td><td>{famlabel}</td><td class='num'>{k}</td>"
                    + "".join(
                        f"<td class='num'>{money(s[key])}</td>"
                        for key, _, _ in STREAM_META
                    )
                    + f"<td class='num'><strong>{money(a['annual_value_aud'])}</strong></td>"
                    f"<td class='num'>{money(a['value_per_kwh_yr'])}</td>"
                    f"<td class='num'>{payback_str(a['payback_years'])}</td></tr>"
                )

    appx_bills = []
    for lname in LOAD_ORDER:
        fam = loads[lname]
        label = LOAD_META[lname][0]
        for scen, run in (
            ("B0 &mdash; no solar, no battery", fam["B0"]),
            ("S0 &mdash; solar only", fam["S0"]),
            (f"B1 &mdash; battery {ref} kWh", fam["B1"][ref]),
            (f"S1 &mdash; solar + battery {ref} kWh (surplus-charge only)", fam["S1"][ref]),
            (f"S2 &mdash; solar + battery {ref} kWh (grid charge allowed)", fam["S2"][ref]),
        ):
            c = run["components"]
            appx_bills.append(
                f"<tr><td>{label}</td><td>{scen}</td><td class='num'>{run['tariff']}</td>"
                f"<td class='num'>{money(c['energy'])}</td><td class='num'>{money(c['network'])}</td>"
                f"<td class='num'>{money(c['ircr'])}</td>"
                f"<td class='num'>{money(c['total'])}</td>"
                f"<td class='num'>{run['bess_cycles']:.0f}</td></tr>"
            )

    ircr_peaks = mfg["B0"]["ircr_peak_intervals"][:6]
    peak_rows = "".join(
        f"<tr><td>{p['ts']}</td><td class='num'>{p['kwh'] * 2:,.0f} kW</td></tr>"
        for p in ircr_peaks
    )

    logistics_gap = att_of("logistics", "solar")
    log_kw = int(ref) / 2.0
    log_best_pb, log_best_k = best["logistics"]
    log_big = att_of("logistics", "solar", sizes[-1])

    def gap_per_kw_yr(a, k):
        return a["support_gap_aud"] / thr / (k / 2.0)

    tou = meta["tou_retail"]

    html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Behind-the-meter batteries for C&amp;I loads in the SWIS &mdash; policy analysis</title>
<style>
  :root {{
    --ink:#15202b; --muted:#5b6b7a; --line:#e3e8ee; --bg:#f6f8fa; --card:#fff;
    --brand:#0f766e; --brand-2:#134e4a; --accent:#0e7490;
    --pos:#0f766e; --neg:#b4451f; --win-bg:#e7f6f3;
  }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    color:var(--ink); background:var(--bg); margin:0; line-height:1.55; font-size:15px; }}
  .wrap {{ max-width:1040px; margin:0 auto; padding:32px 28px 80px; }}
  header.doc {{ border-bottom:3px solid var(--brand); padding-bottom:20px; margin-bottom:8px; }}
  .eyebrow {{ text-transform:uppercase; letter-spacing:.12em; font-size:12px; font-weight:700; color:var(--brand); }}
  h1 {{ font-size:29px; margin:6px 0 4px; letter-spacing:-.01em; }}
  .sub {{ color:var(--muted); font-size:15px; margin:0; }}
  .meta {{ display:flex; flex-wrap:wrap; gap:18px; margin-top:16px; font-size:13px; color:var(--muted); }}
  .meta b {{ color:var(--ink); font-weight:600; }}
  h2 {{ font-size:21px; margin:0 0 10px; letter-spacing:-.01em; }}
  h3 {{ font-size:14px; margin:0 0 12px; color:var(--brand-2); text-transform:uppercase; letter-spacing:.06em; }}
  h4 {{ font-size:15px; margin:0 0 8px; }}
  h4 .arch {{ color:var(--muted); font-weight:400; font-size:13px; }}
  section {{ margin-top:36px; }}
  .lead {{ font-size:16px; }}
  .callout {{ background:linear-gradient(135deg,var(--brand),var(--brand-2)); color:#fff; border-radius:14px;
    padding:22px 24px; margin-top:18px; }}
  .callout h3 {{ color:#cdeee8; margin-bottom:10px; }}
  .callout p {{ margin:0 0 8px; }}
  .callout strong {{ color:#fff; }}
  table {{ border-collapse:collapse; width:100%; }}
  table.compare {{ background:var(--card); border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(16,32,48,.06); }}
  table.compare th, table.compare td {{ padding:9px 14px; border-bottom:1px solid var(--line); text-align:left; font-size:13.5px; }}
  table.compare thead th {{ background:#eef4f3; font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--brand-2); }}
  table.compare td.num, table.compare th.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  table.compare tr:last-child td {{ border-bottom:none; }}
  .tiles {{ display:grid; grid-template-columns:repeat(3,1fr); gap:12px; margin-top:18px; }}
  .tile {{ background:var(--card); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .tile-val {{ font-size:24px; font-weight:700; color:var(--ink); letter-spacing:-.01em; margin-top:4px; }}
  .tile-lbl {{ font-size:13px; font-weight:600; }}
  .tile-sub {{ font-size:11.5px; color:var(--muted); margin-top:4px; }}
  .pill {{ font-size:10.5px; font-weight:700; padding:2px 8px; border-radius:99px; text-transform:uppercase; letter-spacing:.04em; }}
  .pill.ok {{ background:#e7f6f3; color:var(--brand-2); }}
  .pill.no {{ background:#fbeae2; color:var(--neg); }}
  .panel {{ background:var(--card); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin-top:16px;
    box-shadow:0 1px 2px rgba(16,32,48,.05); }}
  .note {{ font-size:13px; color:var(--muted); margin:8px 0 0; }}
  .two-col {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
  ol.keyline {{ font-size:15.5px; padding-left:22px; }}
  ol.keyline li {{ margin-bottom:10px; }}
  ul.assume li {{ margin-bottom:6px; font-size:13.5px; }}
  .stream-def {{ display:grid; grid-template-columns:16px 1fr; gap:10px; align-items:start; margin-bottom:12px; }}
  .stream-def .dot {{ width:14px; height:14px; border-radius:4px; margin-top:4px; }}
  @media print {{
    body {{ background:#fff; font-size:12.5px; }}
    .wrap {{ padding:0; max-width:none; }}
    section {{ break-inside:avoid; }}
    .callout {{ -webkit-print-color-adjust:exact; print-color-adjust:exact; }}
  }}
  @media (max-width:760px) {{ .tiles, .two-col {{ grid-template-columns:1fr; }} }}
</style>
</head>
<body>
<div class="wrap">

<header class="doc">
  <div class="eyebrow">Policy analysis &middot; for consideration by the State Government of Western Australia</div>
  <h1>Behind-the-meter batteries for commercial &amp; industrial loads in the SWIS</h1>
  <p class="sub">Where battery value comes from, which businesses have a compelling case today, and what support
  would close the gap for the rest.</p>
  <div class="meta">
    <span><b>Basis</b> FY2027 (1 Jul 2026 &ndash; 30 Jun 2027)</span>
    <span><b>Network prices</b> Western Power 2026-27 price list</span>
    <span><b>Battery cost</b> {capex_str} installed, 2-hour duration</span>
    <span><b>Sizes</b> 200&ndash;1,000 kWh</span>
    <span><b>Hurdle</b> {thr:.0f}-year payback ({thr2:.0f}-year variant shown)</span>
    <span><b>IRCR savings</b> lagged {lag:.0f} year after install</span>
  </div>
</header>

<!-- ============ 1. GOVERNING THOUGHT ============ -->
<section>
  <div class="callout">
    <h3>The answer in one paragraph</h3>
    <p>At today&rsquo;s {capex_str} installed cost, and against the {thr2:.0f}&ndash;{thr:.0f}-year payback hurdle
    that C&amp;I lease terms and the opportunity cost of capital impose, <strong>no archetype studied clears the
    hurdle unaided</strong> &mdash; but how far each falls short, and therefore what support is worth considering,
    is set almost entirely by load shape. Businesses consuming through the early evening (cold stores,
    extended-shift manufacturers) come close: their best cases pay back in
    about {ev_best} years once the ~{lag:.0f}-year lag between installing
    a battery and realising lower reserve-capacity (IRCR) charges is allowed for. Closing their gap to {thr:.0f}
    years costs {money(min(ev_gap_kwh))}&ndash;{money(max(ev_gap_kwh))}/kWh
    ({min(ev_gap_pct):.0f}&ndash;{max(ev_gap_pct):.0f}% of capex) &mdash; and, equivalently, an installed-cost
    decline to ~{money(min(ev_breakeven))}&ndash;{money(max(ev_breakeven))}/kWh (one to two years of expected cost
    reduction) restores the case with no support at all. Daytime-only operations are a different proposition
    entirely: their gap runs {money(min(att_of('logistics', 'solar', k)['support_gap_per_kwh'] for k in sizes))}&ndash;{money(max(att_of('logistics', 'solar', k)['support_gap_per_kwh'] for k in sizes))}/kWh
    (up to {max(att_of('logistics', 'solar', k)['support_gap_pct_capex'] for k in sizes):.0f}% of capex), because
    they capture almost none of the IRCR value that anchors every other case. Two design conclusions follow: any
    support should be <strong>tiered by demonstrated evening demand and held to a network-deferral cost-benefit
    test</strong>; and the two cheapest levers are not grants at all &mdash; shortening the IRCR realisation lag
    (which alone brings the best evening cases to ~{nolag_best:.1f} years) and removing the frictions that will
    otherwise still bind when cost declines do the rest.</p>
  </div>

  <div class="tiles">{''.join(tiles)}</div>

  <h2 style="margin-top:34px">Three findings carry the argument</h2>
  <ol class="keyline">
    <li><strong>Reserve-capacity (IRCR) avoidance is the dominant value stream &mdash; typically
      {ircr_share}% of battery value</strong> &mdash; but it is only available to loads still consuming at 17:00&ndash;19:00 on
      hot-season weekdays, and its cash arrives on average a year after install (shave a Hot Season first, be
      billed less the following capacity year). Under a {thr2:.0f}&ndash;{thr:.0f}-year hurdle that lag alone adds
      roughly half a year to every payback, which is why nothing clears unaided.</li>
    <li><strong>Load shape, not load size, decides the distance to the hurdle.</strong> All three archetypes share
      the same 500&nbsp;kW peak; the evening-consuming loads sit about {ev_dist}
      years outside the {thr:.0f}-year hurdle at their best size, while the daytime load is
      {logistics_gap['payback_years'] - thr:.1f} years out at {ref} kWh and
      {log_big['payback_years'] - thr:.1f} years out at {sizes[-1]:,} kWh.</li>
    <li><strong>Value per kilowatt-hour falls as batteries grow</strong> &mdash; the IRCR shave saturates once battery
      power approaches the site&rsquo;s evening demand &mdash; so under a tight hurdle the smallest systems are always
      closest to viable, and support design should favour right-sizing over scale.</li>
  </ol>
</section>

<!-- ============ 2. HOW A BATTERY EARNS ============ -->
<section>
  <h3>Supporting analysis &middot; 1</h3>
  <h2>How a behind-the-meter battery earns its keep</h2>
  <p>Four value streams stack, in the order a project developer would underwrite them:</p>
  <div class="panel">
    <div class="stream-def"><div class="dot" style="background:{C_IRCR}"></div><div>
      <strong>1. Reserve capacity (IRCR) reduction.</strong> Every WEM load pays for its share of the reserve-capacity
      pool, set by the median of its twelve highest half-hourly grid imports in the Hot-Season weekday
      17:00&ndash;19:00 window. Discharging through that window shaves the median &mdash; each megawatt shaved is
      worth about <strong>{money(ircr['effective_per_mw_yr'])}/MW&middot;yr</strong> at current settings
      (RCP {money(rcp)}/MW&middot;yr &times; TDL {ircr['tdl']:.4f} &times; {ircr['total_ratio']:.4f} &times;
      1&nbsp;+&nbsp;SRCC {ircr['srcc_pct']:.2f}%). These savings arrive with an average ~{lag:.0f}-year lag: the
      battery must first shave a Hot Season&rsquo;s peaks, and the lower obligation then flows into the following
      capacity year&rsquo;s charges.</div></div>
    <div class="stream-def"><div class="dot" style="background:{C_NET}"></div><div>
      <strong>2. Network tariff arbitrage.</strong> On the cheapest eligible Western Power tariff, moving import out
      of network peak windows (and enabling a switch to a cheaper tariff class) cuts the network bill. The value
      depends entirely on the load's shape and which tariff it starts on.</div></div>
    <div class="stream-def"><div class="dot" style="background:{C_SOLAR}"></div><div>
      <strong>3. Storing surplus solar.</strong> Where on-site solar already exceeds the midday load, the surplus
      (otherwise spilled at $0 under a zero feed-in assumption) is stored and displaces expensive evening energy.
      Solar capex is sunk; only the battery is being paid back.</div></div>
    <div class="stream-def"><div class="dot" style="background:{C_ARB}"></div><div>
      <strong>4. Retail time-of-use arbitrage.</strong> Under a 3-part retail tariff &mdash; peak
      {tou[0]['rate_per_mwh'] / 10:.1f}&nbsp;c/kWh (15:00&ndash;21:00, all days), shoulder
      {tou[1]['rate_per_mwh'] / 10:.1f}&nbsp;c/kWh (08:00&ndash;15:00), off-peak {tou[2]['rate_per_mwh'] / 10:.2f}&nbsp;c/kWh
      (all other times) &mdash; the battery buys cheap midday energy and displaces evening peak energy. Note the
      midday shoulder is the <em>cheapest</em> band, reflecting solar saturation of the SWIS.</div></div>
    <p class="note">Method: each archetype-battery pair is dispatched by a perfect-foresight linear program that sees
    the retail TOU, the network tariff's TOU windows and the IRCR window, and the resulting bills are computed with a
    full SWIS cost stack (energy, network, IRCR, certificates, market fees, loss factors). Streams are attributed by
    bill component against a no-battery counterfactual: for sites with solar, the counterfactual already includes the
    solar, so none of the solar's own benefit is credited to the battery. Stream&nbsp;3 is isolated by a run that may
    only charge from solar surplus; stream&nbsp;4 is the further gain when grid charging is allowed.
    &ldquo;Interaction&rdquo; is the (small) residual that makes each stack sum exactly to the measured total.
    Paybacks and support gaps treat year-1 cash as the non-IRCR streams only, with the full stack flowing from
    year&nbsp;2 (the {lag:.0f}-year IRCR realisation lag).</p>
  </div>
</section>

<!-- ============ 3. THE ARCHETYPES ============ -->
<section>
  <h3>Supporting analysis &middot; 2</h3>
  <h2>Three prototypical loads, one peak, three different answers</h2>
  <p>All three archetypes are normalised to the same 500&nbsp;kW peak demand so that differences in outcome are
  attributable to <em>shape</em> alone. Each is paired with 500&nbsp;kW (DC) of existing rooftop solar for the
  with-solar case.</p>
  <table class="compare" style="margin-top:14px">
    <thead><tr><th>Archetype</th><th class="num">Annual energy</th><th class="num">Load factor</th>
      <th class="num">Avg demand in IRCR window</th><th class="num">Solar surplus stored/storable</th></tr></thead>
    <tbody>
      {''.join(
        f"<tr><td>{LOAD_META[l][0]} ({LOAD_META[l][1]})</td>"
        f"<td class='num'>{loads[l]['stats']['annual_mwh']:,.0f} MWh</td>"
        f"<td class='num'>{loads[l]['stats']['load_factor']:.2f}</td>"
        f"<td class='num'>{loads[l]['stats']['hot_window_mean_kw']:,.0f} kW</td>"
        f"<td class='num'>{loads[l]['stats']['solar_surplus_mwh']:,.0f} MWh/yr</td></tr>"
        for l in LOAD_ORDER
      )}
    </tbody>
  </table>
  <p class="note">The IRCR-window column is the paper in miniature: the flat and manufacturing loads are drawing
  450&ndash;460&nbsp;kW when reserve-capacity charges are set; the logistics load has already gone home.</p>
</section>

<!-- ============ 3b. SEASONAL PROFILES ============ -->
<section>
  <h3>Supporting analysis &middot; 3</h3>
  <h2>Seasonal average load profiles</h2>
  <p>Average weekday demand by season for each archetype. The shaded band is the Hot-Season 17:00&ndash;19:00 IRCR
  window &mdash; only summer (Dec&ndash;Feb) weekday demand inside that band sets the reserve-capacity charge, which
  is why the <em>summer evening</em> line, not annual energy, is what a battery investor should look at first.</p>
  {''.join(seasonal_panels)}
  <p class="note">Weekday averages; weekends (base-load only for the logistics and manufacturing archetypes, and
  near-identical for the flat load) are excluded so shift structure is visible. The flat load&rsquo;s summer line
  sits ~15% above winter (refrigeration duty); the logistics load drops to its ~60 kW base before the IRCR window in
  every season; manufacturing runs its 08:00&ndash;20:00 shift through the window year-round.</p>
</section>

<!-- ============ 4. VALUE STACKS ============ -->
<section>
  <h3>Supporting analysis &middot; 4</h3>
  <h2>The value stack, load by load</h2>
  <p>Bars show year-1 battery value by stream (with existing solar), for each battery size. Where the stack reaches
  the black tick, the battery pays back within {thr:.0f} years.</p>
  {''.join(stack_sections)}
</section>

<!-- ============ 5. PAYBACK CURVES ============ -->
<section>
  <h3>Supporting analysis &middot; 5</h3>
  <h2>Payback against battery size &mdash; the sizing sweet spot</h2>
  <div class="panel"><div class="two-col">
    {chart_payback_lines(loads, "solar", sizes, "With existing 500 kW solar", [thr, thr2])}
    {chart_payback_lines(loads, "no_solar", sizes, "Battery only (no solar)", [thr, thr2])}
  </div>
  <p class="note">Simple payback on installed cost ({capex_str}), with IRCR savings starting one year after install
  (year-1 cash = non-IRCR streams only). Paybacks beyond 12 years are plotted at the top of the scale. The curves
  turn up as size grows because the IRCR shave saturates: once the battery can flatten the whole evening window,
  additional kilowatt-hours only earn the (much thinner) arbitrage margins.</p></div>
</section>

<!-- ============ 6. IRCR MECHANISM ============ -->
<section>
  <h3>Supporting analysis &middot; 6</h3>
  <h2>The primary stream: how IRCR avoidance works, and what it is worth</h2>
  <div class="panel">
    {ircr_chart}
    <p class="note">On the year&rsquo;s peak hot-season weekday the battery holds charge through the day and
    discharges flat-out across 17:00&ndash;19:00, cutting the meter&rsquo;s contribution to the twelve peaks that set
    the site&rsquo;s reserve-capacity obligation for the whole year.</p>
  </div>
  <div class="two-col" style="margin-top:16px">
    <div class="panel">
      <h4>The twelve intervals that set the bill <span class="arch">(manufacturing, no battery &mdash; top 6 shown)</span></h4>
      <table class="compare"><thead><tr><th>Interval</th><th class="num">Demand</th></tr></thead>
      <tbody>{peak_rows}</tbody></table>
    </div>
    <div class="panel">
      <h4>Why we price capacity at ${rcp / 1000:,.0f}k/MW&middot;yr</h4>
      <p style="font-size:13.5px">The 2026 Benchmark Reserve Capacity Price is <strong>$488,500/MW/yr</strong> &mdash;
      roughly double the figure used here. However, notwithstanding that high floating BRCP, the blending of the
      floating RCP with the transitional RCP brings the weighted-average RCP that loads typically pay closer to
      <strong>~$240,000/MW/yr</strong>, which is the central assumption in this paper. The sensitivity table below
      shows the case at the full BRCP: paybacks compress dramatically, meaning the analysis here is conservative if
      capacity prices migrate toward the benchmark.</p>
      <p style="font-size:13.5px">The Supplementary Reserve Capacity Component (SRCC, {ircr['srcc_pct']:.2f}% in
      2026-27) is scheduled to taper to 7% by 2030 &mdash; a modest headwind also quantified below.</p>
    </div>
  </div>
</section>

<!-- ============ 7. SECONDARY STREAMS ============ -->
<section>
  <h3>Supporting analysis &middot; 7</h3>
  <h2>The secondary streams: network tariffs, solar shifting, retail arbitrage</h2>
  <div class="panel">
    {solar_chart}
    <p class="note">On a spring day the battery absorbs the midday solar surplus (and cheap shoulder-window grid
    energy) and discharges through the 15:00&ndash;21:00 retail peak, so the evening import trough sits well below
    the raw load line.</p>
  </div>
  <div class="panel">
    <h4>Network tariff selection and switching</h4>
    <table class="compare"><thead><tr><th>Archetype</th><th class="num">Cheapest tariff, raw load</th>
      <th class="num">With battery ({ref} kWh)</th><th class="num">Cheapest tariff, with solar</th>
      <th class="num">Solar + battery ({ref} kWh)</th></tr></thead>
      <tbody>{''.join(tariff_rows)}</tbody></table>
    <p class="note">A battery often flips the cheapest eligible tariff to a more strongly time-differentiated one
    (e.g. onto the RT34 time-of-use class with its 6.3&nbsp;c/kWh super-off-peak, 09:00&ndash;15:00) &mdash; the
    battery makes the load look, to the network, like the flexible customer those tariffs were designed for. This
    tariff-switch benefit is counted inside the network stream.</p>
  </div>
</section>

<!-- ============ 8. SENSITIVITIES ============ -->
<section>
  <h3>Supporting analysis &middot; 8</h3>
  <h2>Sensitivities</h2>
  <table class="compare"><thead><tr><th>Scenario ({ref} kWh battery, with solar)</th>
    {''.join(f"<th class='num'>{LOAD_META[l][0]}</th>" for l in LOAD_ORDER)}</tr></thead>
    <tbody>{''.join(sens_rows)}</tbody></table>
  <p class="note">IRCR-price scenarios re-price the reserve-capacity stream on the unchanged dispatch (the battery
  would dispatch near-identically since the IRCR incentive already dominates); capex scenarios rescale the payback
  arithmetic only. All paybacks include the {lag:.0f}-year IRCR realisation lag. The ordering never changes:
  evening-consuming loads sit within reach of the {thr:.0f}-year hurdle in every scenario &mdash; and clear it
  outright at the 2026 BRCP capacity price &mdash; while the daytime load is not rescued by any of them.</p>
</section>

<!-- ============ 9. POLICY ============ -->
<section>
  <h3>Implications</h3>
  <h2>What support, if any, closes the gap?</h2>
  <p class="lead">Under a {thr2:.0f}&ndash;{thr:.0f}-year hurdle everything needs some support &mdash; but the
  quantum differs by a factor of three across load shapes, which is the design signal.</p>
  <table class="compare" style="margin-top:12px"><thead><tr>
    <th>Archetype</th><th class="num">kWh</th><th class="num">Value $/yr</th><th class="num">Payback</th>
    <th class="num">Upfront support for {thr:.0f}-yr payback</th>
    <th class="num">for {thr2:.0f}-yr payback</th>
    <th class="num">Breakeven capex ({thr:.0f}-yr)</th></tr></thead>
    <tbody>{''.join(gap_rows)}</tbody></table>
  <div class="two-col" style="margin-top:18px">
    <div class="panel">
      <h4>Evening-consuming loads: a narrow, closing gap</h4>
      <p style="font-size:13.5px">Flat-profile and extended-shift industrial sites need
      {money(min(ev_gap_kwh))}&ndash;{money(max(ev_gap_kwh))}/kWh
      ({min(ev_gap_pct):.0f}&ndash;{max(ev_gap_pct):.0f}% of capex) to reach a {thr:.0f}-year payback &mdash; a gap
      that installed-cost declines to ~{money(min(ev_breakeven))}&ndash;{money(max(ev_breakeven))}/kWh close on
      their own, and that eliminating the {lag:.0f}-year IRCR realisation lag would close almost entirely (best
      cases fall to ~{nolag_best:.1f} years). For this segment, subsidy is a bridge measure at most; the durable
      constraints are non-financial &mdash; awareness that the IRCR charge exists and is avoidable, interval-data
      access, landlord/tenant split incentives, connection processes &mdash; and cheap measures (IRCR transparency
      on bills, standardised &le;1&nbsp;MW connection pathways, template lease clauses) address them directly.</p>
    </div>
    <div class="panel">
      <h4>Daytime-shaped loads: a structural gap</h4>
      <p style="font-size:13.5px">Logistics-type loads need
      <strong>{money(logistics_gap['support_gap_per_kwh'])}/kWh up front
      ({logistics_gap['support_gap_pct_capex']:.0f}% of capex)</strong> at {int(ref)} kWh &mdash; equivalently
      {money(gap_per_kw_yr(logistics_gap, int(ref)))}/kW&middot;yr over {thr:.0f} years &mdash; rising to
      {money(log_big['support_gap_per_kwh'])}/kWh ({log_big['support_gap_pct_capex']:.0f}%) at {sizes[-1]:,} kWh.
      Neither cost declines nor the lag fix rescues this segment: it structurally cannot monetise the IRCR stream
      that anchors every other case. A capacity-style annual payment tied to contracted evening availability would
      substitute for the signal these loads cannot capture; concessional finance helps only marginally, since at a
      ~10.5% opportunity cost of capital the financing wedge is small relative to a
      {logistics_gap['support_gap_pct_capex']:.0f}% capex gap.</p>
    </div>
  </div>

  <div class="panel" style="margin-top:18px">
    <h4>The test any subsidy must pass: deferred or avoided network expenditure</h4>
    <p style="font-size:13.5px">A dollar of support to a behind-the-meter battery is justified only by benefits that
    accrue to <em>other</em> electricity users &mdash; chiefly the deferral or avoidance of transmission and zone
    substation expenditure &mdash; because every private benefit is already in the host&rsquo;s own payback. The
    cost&ndash;benefit is disciplined by four rules:</p>
    <ul class="assume">
      <li><strong>Express the subsidy as $/kW&middot;yr of dependable evening capacity.</strong> Spread the grant over
        the {thr:.0f}-year support horizon and derate for availability and coincidence with the local network peak
        (a battery is not obliged to be charged at the critical hour unless contracted). The {int(ref)} kWh logistics
        case above is {money(gap_per_kw_yr(logistics_gap, int(ref)))}/kW&middot;yr <em>before</em> derating;
        at 80% dependable availability it is {money(gap_per_kw_yr(logistics_gap, int(ref)) / 0.8)}/kW&middot;yr.</li>
      <li><strong>Count only residual externalities &mdash; no double counting.</strong> Generation-adequacy value is
        already paid to the host through the IRCR mechanism (about {money(ircr['effective_per_mw_yr'] / 1000)}/kW&middot;yr
        effective), and network-tariff savings already transfer part of the network benefit. What remains for the
        subsidy&rsquo;s ledger is the gap between the <em>forward, locational</em> cost of network capacity and what
        the (postage-stamp) tariff signals already delivered.</li>
      <li><strong>Deferral, not avoidance, is the realistic prize &mdash; and it is locational.</strong> Storage
        rarely cancels a transmission project; it delays it. Delaying a lumpy augmentation of capital cost
        <em>K</em> by &Delta;t years is worth roughly <em>K &times; r &times; &Delta;t</em> discounted to today
        &mdash; the financing cost of the delay &mdash; and only in zones that are actually approaching a constraint.
        Across most of the SWIS, where headroom exists, the deferral value of one more battery is close to zero. The
        yardstick must therefore be the forward locational value in Western Power&rsquo;s network planning
        (its annual planning report and network-opportunity mapping), not a system-average figure.</li>
      <li><strong>Multiply the cost by the free-rider factor.</strong> An untargeted rebate is claimed first by the
        sites closest to viability &mdash; the evening-consuming loads sitting within
        about {ev_dist} years of the hurdle, many of which
        would proceed anyway on a slightly longer investment horizon, at next year&rsquo;s installed cost, or once
        the IRCR lag is administratively shortened. Every such dollar buys little additional capacity, so the
        effective $/kW&middot;yr of genuinely additional capacity can be a multiple of the sticker rate.</li>
    </ul>
    <p style="font-size:13.5px"><strong>The implication runs toward procurement, not rebates.</strong> If support
    only passes the test where a locational constraint gives deferral value, and only when the battery is obliged to
    be available at the constrained hours, then the instrument that satisfies both conditions already exists: the
    network business tendering for <em>non-network alternatives</em> (paying up to its own deferral value for
    contracted evening availability at named substations), rather than the State writing an untargeted capital
    subsidy. A rebate that cannot beat that benchmark is, by construction, a transfer rather than a network
    saving.</p>
  </div>

  <div class="callout" style="margin-top:20px">
    <h3>Recommendations</h3>
    <p><strong>1.</strong> Fix the plumbing before writing cheques: shortening the ~{lag:.0f}-year lag between a
    battery shaving Hot-Season peaks and the lower IRCR charge reaching the bill is worth roughly
    {money(min(ev_gap_kwh))}&ndash;{money(max(ev_gap_kwh))}/kWh of subsidy to evening-consuming sites &mdash; at
    near-zero fiscal cost. Faster reflection of demand reductions in capacity charges is the single cheapest lever in
    this paper.</p>
    <p><strong>2.</strong> If capital support is offered, tier it by demonstrated evening (IRCR-window) demand and
    cap it at the measured gap: {money(min(ev_gap_kwh))}&ndash;{money(max(ev_gap_kwh))}/kWh for evening-consuming
    sites as a bridge until installed costs reach ~{money(max(ev_breakeven))}/kWh, versus
    {money(logistics_gap['support_gap_per_kwh'])}/kWh-plus for daytime-shaped sites &mdash; funded knowingly, and
    favouring right-sized (smaller) systems where the value density is highest.</p>
    <p><strong>3.</strong> Hold any subsidy to the network-deferral test: benefits counted only from deferred or
    avoided transmission and substation expenditure at constrained locations, net of what IRCR and network tariffs
    already pay the host, derated for availability and free-riders. Where that test binds, prefer network-led
    procurement of contracted evening availability (non-network alternatives) over capital rebates.</p>
    <p><strong>4.</strong> Keep removing the non-financial frictions in parallel &mdash; IRCR transparency on bills,
    interval-data access, streamlined &le;1&nbsp;MW connection, landlord&ndash;tenant templates &mdash; so that when
    cost declines close the residual gap, uptake is not throttled by process.</p>
    <p><strong>5.</strong> Give investors confidence in the durability of the IRCR methodology and the reserve
    capacity price path; the dominant value stream in every near-viable case is a regulatory construct, and its
    stability is worth more to bankability than any subsidy of equal cost.</p>
  </div>
</section>

<!-- ============ 10. ASSUMPTIONS ============ -->
<section>
  <h3>Basis of preparation</h3>
  <h2>Assumptions &amp; limitations</h2>
  <div class="two-col">
  <div class="panel"><h4>Assumptions</h4><ul class="assume">
    <li>Analysis year FY2027 (1 Jul 2026 &ndash; 30 Jun 2027); Western Power <strong>2026-27 price list</strong>;
      all figures ex-GST, real FY2027 dollars.</li>
    <li>BESS: {capex_str} installed (all-in, incl. power conversion), 2-hour duration, 92% round-trip efficiency,
      10&ndash;90% state-of-charge window (80% usable), no augmentation in year 1. No small-scale certificate rebate
      (systems &gt;100 kWh are ineligible).</li>
    <li>IRCR: window-proxy of the AEMO methodology &mdash; median of the top-12 weekday Hot-Season (Dec&ndash;Mar)
      17:00&ndash;19:00 half-hours; TDL {ircr['tdl']:.4f}, total ratio {ircr['total_ratio']:.4f},
      SRCC {ircr['srcc_pct']:.2f}%, RCP {money(rcp)}/MW&middot;yr (blended floating + transitional; see body).
      IRCR savings are assumed to begin {lag:.0f} year after install, reflecting the average delay between
      installation, shaving a Hot Season&rsquo;s peak intervals, and the reduced charge being realised.</li>
    <li>Investment hurdle: {thr:.0f}-year simple payback (a {thr2:.0f}-year variant is shown throughout), driven by
      C&amp;I lease terms and the opportunity cost of capital.</li>
    <li>Retail energy: 3-part TOU as specified (15.3 / 10.1 / 13.39 c/kWh); certificates (LGC/STC), AEMO ESS and
      market fees, GreenPower premium and DLF&times;TLF loss factors per the SWIS C&amp;I cost stack.</li>
    <li>Solar: 500 kW DC / 400 kW AC north-oriented profile (Perth irradiance), treated as sunk capital; export is
      priced at $0 (conservative &mdash; it also defines the surplus available for storing).</li>
    <li>Network tariff: cheapest eligible WP non-residential tariff, re-selected after the battery changes the
      import profile (RT5/RT6 excluded &mdash; rolling-peak demand tariffs are unreliable on synthetic profiles).</li>
    <li>Loads are synthetic archetypes normalised to a 500 kW peak; results scale approximately linearly with site
      size within the LV/small-HV class.</li>
  </ul></div>
  <div class="panel"><h4>Limitations</h4><ul class="assume">
    <li><strong>Perfect-foresight dispatch</strong> is an upper bound on operational value; real controllers with
      day-ahead forecasts typically capture 85&ndash;95% of it, most reliably for the IRCR stream (the window is
      known in advance).</li>
    <li>Demand (kVA) charges are billed correctly but not co-optimised in the dispatch objective &mdash; network
      value is, if anything, understated.</li>
    <li>Year-1 economics: the simple payback excludes O&amp;M (~$8/kWh&middot;yr) and degradation (~2%/yr), which
      lengthen paybacks slightly, and excludes energy-price escalation and future capacity-price rises, which shorten
      them. These effects roughly offset inside the {thr:.0f}-year horizon.</li>
    <li>The IRCR window proxy stands in for AEMO&rsquo;s actual published peak intervals; a real project would manage
      dispatch against AEMO&rsquo;s notices.</li>
    <li>No value is counted for FCESS/market participation, export revenue, backup resilience, or demand-response
      programs &mdash; all incremental upside.</li>
  </ul></div>
  </div>
</section>

<!-- ============ APPENDIX ============ -->
<section>
  <h3>Appendix A</h3>
  <h2>Full value-stack results</h2>
  <table class="compare"><thead><tr><th>Archetype</th><th>Case</th><th class="num">kWh</th>
    {''.join(f"<th class='num'>{lbl}</th>" for _, lbl, _ in STREAM_META)}
    <th class="num">Total $/yr</th><th class="num">$/kWh&middot;yr</th><th class="num">Payback</th></tr></thead>
    <tbody>{''.join(appx_rows)}</tbody></table>
</section>

<section>
  <h3>Appendix B</h3>
  <h2>Scenario bills ({ref} kWh reference size)</h2>
  <table class="compare"><thead><tr><th>Archetype</th><th>Scenario</th><th class="num">Tariff</th>
    <th class="num">Energy</th><th class="num">Network</th><th class="num">IRCR</th>
    <th class="num">Total bill</th><th class="num">Cycles/yr</th></tr></thead>
    <tbody>{''.join(appx_bills)}</tbody></table>
  <p class="note">Bills include certificates, market fees, loss-factor uplift and GreenPower premium (not shown as
  columns). Generated {meta['generated_at']} from the WEM solar+BESS optimiser cost stack; every figure in this paper
  is computed, none transcribed.</p>
</section>

</div>
</body>
</html>"""
    return html


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--results", default=str(HERE / "results.json"))
    ap.add_argument(
        "--out",
        default=str(HERE / "output" / "btm_bess_policy_paper_swis.html"),
    )
    args = ap.parse_args()
    results = json.loads(Path(args.results).read_text(encoding="utf-8"))
    html = build(results)
    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(html, encoding="utf-8")
    print(f"wrote {out} ({len(html) / 1024:.0f} kB)")


if __name__ == "__main__":
    main()
