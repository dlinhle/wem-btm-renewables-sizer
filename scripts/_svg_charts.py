"""Inline-SVG chart primitives for the standalone HTML reports.

Extracted from ``gen_l56_pv_report.py`` so a second report can reuse them
instead of carrying a fourth copy. Two changes were needed to make them
reusable at all:

* the originals bake ``" kWp"`` and ``" MWh"`` into their tooltip strings, so
  any chart with a month or half-hour x-axis renders ``"Jan kWp"``. Both units
  are now ``xunit`` / ``yunit`` keyword arguments defaulting to ``""``.
* ``stacked_chart`` is hard-wired to exactly two series. ``stacked_chart_n``
  generalises it, which a five-component stack needs.

Everything renders as a single ``<svg viewBox=...>`` string with no external
assets, so a report survives being emailed around. Colour never appears here:
marks carry a CSS class (``s0``..``s5``) and the report's ``<style>`` block
binds those to :mod:`wem_solar_bess_optimiser.branding` tokens per theme.

The existing three report generators are deliberately left on their own
copies -- they are pinned against committed artefacts and re-rendering them is
not this module's job.
"""
from __future__ import annotations

import html
import math


# ---- formatters ------------------------------------------------------------

def money(x, dp=0):
    """Currency. Negatives read '-$1,234', never '$-1,234'."""
    if x is None:
        return "-"
    sign = "-" if x < 0 else ""
    return sign + "$" + format(round(abs(x), dp), ",." + str(dp) + "f")


def num(x, dp=1):
    return "-" if x is None else format(x, ",." + str(dp) + "f")


def pct(x, dp=1):
    return "-" if x is None else format(x, "." + str(dp) + "f") + "%"


def esc(s):
    return html.escape(str(s))


NL = "&#10;"          # newline inside an SVG data-* tooltip attribute


def _tip(label, xunit):
    """Tooltip head: the x-value, with its unit only when there is one."""
    return esc(label) + (" " + esc(xunit) if xunit else "")


def _u(text, unit):
    return text + " " + esc(unit) if unit else text


# ---- axes ------------------------------------------------------------------

def axes(w, h, pad, xlabel, ylabel, xticks, yticks, ymax, ymin=0.0,
         xtick_every=1):
    """Recessive grid + axis labels. Returns ``(svg_fragment, x_of, y_of)``.

    ``xtick_every`` thins the x labels for dense axes (365 days, 336 half
    hours) while leaving the scale itself untouched.
    """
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
        out.append('<line class="grid" x1="%s" y1="%.1f" x2="%s" y2="%.1f"/>' % (x0, yy, x1, yy))
        lab = t if isinstance(t, str) else format(t, ",.0f")
        out.append('<text class="tick" x="%s" y="%.1f" text-anchor="end">%s</text>'
                   % (x0 - 8, yy + 4, esc(lab)))
    out.append('<line class="axis" x1="%s" y1="%s" x2="%s" y2="%s"/>' % (x0, y0, x1, y0))
    for i, lab in enumerate(xticks):
        if i % xtick_every and i != len(xticks) - 1:
            continue
        xx = x_of(i, len(xticks))
        out.append('<text class="tick" x="%.1f" y="%s" text-anchor="middle">%s</text>'
                   % (xx, y0 + 18, esc(lab)))
    if xlabel:
        out.append('<text class="axlabel" x="%.1f" y="%s" text-anchor="middle">%s</text>'
                   % ((x0 + x1) / 2, h - 4, esc(xlabel)))
    if ylabel:
        out.append('<text class="axlabel" transform="translate(13,%.1f) rotate(-90)" '
                   'text-anchor="middle">%s</text>' % ((y0 + y1) / 2, esc(ylabel)))
    return "\n".join(out), x_of, y_of


# ---- charts ----------------------------------------------------------------

def bar_chart(labels, values, ymax, yticks, xlabel, ylabel, fmt, *,
              xunit="", w=720, h=300, cls="s0", label_every=2):
    """Single-series bars. One series -> the title names it, no legend box."""
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, _x, y_of = axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax)
    x0, x1 = pad["l"], w - pad["r"]
    n = len(labels)
    slot = (x1 - x0) / max(n, 1)
    bw = min(46, slot * 0.62)
    base = y_of(0)
    bars = []
    for i, (lab, v) in enumerate(zip(labels, values)):
        cx = x0 + slot * (i + 0.5)
        top = y_of(v)
        hgt = max(0.0, base - top)
        bars.append(
            '<g class="mk" tabindex="0" data-t="%s%s%s">'
            '<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" rx="4" class="%s"/>'
            '<rect x="%.1f" y="%s" width="%.1f" height="%.1f" fill="transparent"/></g>'
            % (_tip(lab, xunit), NL, esc(fmt(v)),
               cx - bw / 2, top, bw, hgt, cls,
               cx - slot / 2, pad["t"], slot, base - pad["t"]))
        if v > 0 and label_every and (i == n - 1 or i % label_every == 0):
            bars.append('<text class="dlab" x="%.1f" y="%.1f" text-anchor="middle">%s</text>'
                        % (cx, top - 7, esc(fmt(v))))
    return '<svg viewBox="0 0 %s %s" role="img" class="chart">%s%s</svg>' % (w, h, ax, "".join(bars))


def stacked_chart_n(labels, series, ymax, yticks, xlabel, ylabel, *,
                    xunit="", yunit="", fmt=None, w=720, h=310, caps=None,
                    show_total=True):
    """N-series stacked bars. ``series = [(name, values, css_class)]``.

    Generalises the two-series ``stacked_chart``: keeps its 2 px surface gap
    between segments and emits one tooltip group per bar listing every series.
    ``caps`` optionally draws a sensitivity whisker per bar as ``[(lo, hi)]``.
    """
    fmt = fmt or (lambda v: num(v))
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, _x, y_of = axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax)
    x0, x1 = pad["l"], w - pad["r"]
    slot = (x1 - x0) / max(len(labels), 1)
    bw = min(46, slot * 0.62)
    base = y_of(0)
    out = []
    for i, lab in enumerate(labels):
        cx = x0 + slot * (i + 0.5)
        run = 0.0
        segs = []
        tip = [_tip(lab, xunit)]
        for name, vals, cls in series:
            v = vals[i]
            lo_y, hi_y = y_of(run), y_of(run + v)
            seg_h = max(0.0, lo_y - hi_y - 2)          # 2px surface gap
            if seg_h > 0.6:
                segs.append('<rect x="%.1f" y="%.1f" width="%.1f" height="%.1f" '
                            'rx="3" class="%s"/>' % (cx - bw / 2, hi_y, bw, seg_h, cls))
            tip.append("%s: %s" % (esc(name), _u(esc(fmt(v)), yunit)))
            run += v
        if show_total:
            tip.append("Total: %s" % _u(esc(fmt(run)), yunit))
        out.append('<g class="mk" tabindex="0" data-t="%s">' % NL.join(tip))
        out.extend(segs)
        if caps and caps[i] is not None:
            lo, hi = caps[i]
            out.append('<line class="cap" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>'
                       % (cx, y_of(lo), cx, y_of(hi)))
            for v in (lo, hi):
                out.append('<line class="cap" x1="%.1f" y1="%.1f" x2="%.1f" y2="%.1f"/>'
                           % (cx - bw / 4, y_of(v), cx + bw / 4, y_of(v)))
        out.append('<rect x="%.1f" y="%s" width="%.1f" height="%.1f" '
                   'fill="transparent"/></g>' % (cx - slot / 2, pad["t"], slot, base - pad["t"]))
    return '<svg viewBox="0 0 %s %s" role="img" class="chart">%s%s</svg>' % (w, h, ax, "".join(out))


def stacked_area_chart(labels, series, ymax, yticks, xlabel, ylabel, *,
                       xunit="", yunit="", fmt=None, w=980, h=330,
                       xtick_every=1, tip_cols=24, agg="sum"):
    """N-series stacked filled areas over a dense x-axis.

    Each band is one ``<path>`` (forward along its upper edge, back along the
    lower), so 365 x-points cost one path per series rather than one rect per
    point. Tooltips attach to ``tip_cols`` invisible column rects instead of
    per-point groups, which keeps the DOM small enough to stay interactive.
    ``agg`` controls how a column's tooltip summarises the points it spans.
    """
    fmt = fmt or (lambda v: num(v))
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, x_of, y_of = axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax,
                          xtick_every=xtick_every)
    n = len(labels)
    lower = [0.0] * n
    out = []
    for name, vals, cls in series:
        upper = [lower[i] + vals[i] for i in range(n)]
        fwd = " ".join(("M" if i == 0 else "L") + "%.1f,%.1f" % (x_of(i, n), y_of(upper[i]))
                       for i in range(n))
        back = " ".join("L%.1f,%.1f" % (x_of(i, n), y_of(lower[i])) for i in range(n - 1, -1, -1))
        out.append('<path d="%s %s Z" class="ar %s"/>' % (fwd, back, cls))
        lower = upper
    x0, x1 = pad["l"], w - pad["r"]
    step = max(1, n // max(tip_cols, 1))
    for i in range(0, n, step):
        j = min(i + step, n) - 1
        xa, xb = x_of(i, n), x_of(j, n)
        wid = max(2.0, (xb - xa) + (x1 - x0) / max(n - 1, 1))
        lab = labels[i] if i == j else "%s - %s" % (labels[i], labels[j])
        tip = [_tip(lab, xunit)]
        for name, vals, _cls in series:
            chunk = vals[i:j + 1]
            v = sum(chunk) if agg == "sum" else (sum(chunk) / len(chunk))
            tip.append("%s: %s" % (esc(name), _u(esc(fmt(v)), yunit)))
        out.append('<g class="mk" tabindex="0" data-t="%s">'
                   '<rect x="%.1f" y="%s" width="%.1f" height="%.1f" '
                   'fill="transparent"/></g>'
                   % (NL.join(tip), xa, pad["t"], wid, y_of(0) - pad["t"]))
    return '<svg viewBox="0 0 %s %s" role="img" class="chart">%s%s</svg>' % (w, h, ax, "".join(out))


def line_chart(labels, series, ymax, yticks, xlabel, ylabel, fmt, *,
               xunit="", ymin=0.0, w=720, h=300, markers=True,
               shade_spans=(), xtick_every=1, end_labels=True, tip_cols=0):
    """``series = [(name, values, css_class)]``.

    ``markers=False`` drops the per-point ``<g class="mk">`` plus two circles,
    which is what makes a 336-point peak week or a 361-point duration curve
    viable -- ``tip_cols`` then restores hover via a handful of column
    hit-rects. ``shade_spans = [(i0, i1, css_class)]`` paints recessive
    background bands, used to mark synthesised regions.
    """
    pad = {"l": 74, "r": 18, "t": 14, "b": 46}
    ax, x_of, y_of = axes(w, h, pad, xlabel, ylabel, labels, yticks, ymax, ymin,
                          xtick_every=xtick_every)
    n = len(labels)
    out = []
    for i0, i1, cls in shade_spans:
        xa, xb = x_of(i0, n), x_of(i1, n)
        out.append('<rect class="%s" x="%.1f" y="%s" width="%.1f" height="%.1f"/>'
                   % (cls, xa, pad["t"], max(1.0, xb - xa), y_of(ymin) - pad["t"]))
    out.append(ax)
    for name, vals, cls in series:
        pts = [(x_of(i, n), y_of(v)) for i, v in enumerate(vals)]
        d = " ".join(("M" if i == 0 else "L") + "%.1f,%.1f" % (x, y)
                     for i, (x, y) in enumerate(pts))
        out.append('<path d="%s" class="ln %s"/>' % (d, cls))
        if markers:
            for i, (x, y) in enumerate(pts):
                out.append('<g class="mk" tabindex="0" data-t="%s%s%s: %s">'
                           '<circle cx="%.1f" cy="%.1f" r="4.5" class="pt %s"/>'
                           '<circle cx="%.1f" cy="%.1f" r="14" fill="transparent"/></g>'
                           % (_tip(labels[i], xunit), NL, esc(name), esc(fmt(vals[i])),
                              x, y, cls, x, y))
        if end_labels:
            out.append('<text class="dlab" x="%.1f" y="%.1f" text-anchor="end">%s</text>'
                       % (pts[-1][0], pts[-1][1] - 11, esc(fmt(vals[-1]))))
    if tip_cols and not markers:
        x0, x1 = pad["l"], w - pad["r"]
        step = max(1, n // tip_cols)
        for i in range(0, n, step):
            j = min(i + step, n) - 1
            xa, xb = x_of(i, n), x_of(j, n)
            wid = max(2.0, (xb - xa) + (x1 - x0) / max(n - 1, 1))
            lab = labels[i] if i == j else "%s - %s" % (labels[i], labels[j])
            tip = [_tip(lab, xunit)]
            for name, vals, _cls in series:
                tip.append("%s: %s" % (esc(name), esc(fmt(max(vals[i:j + 1])))))
            out.append('<g class="mk" tabindex="0" data-t="%s">'
                       '<rect x="%.1f" y="%s" width="%.1f" height="%.1f" '
                       'fill="transparent"/></g>'
                       % (NL.join(tip), xa, pad["t"], wid, y_of(ymin) - pad["t"]))
    return '<svg viewBox="0 0 %s %s" role="img" class="chart">%s</svg>' % (w, h, "".join(out))


def legend(items):
    sw = "".join('<span class="lg"><i class="%s"></i>%s</span>' % (c, esc(n)) for n, c in items)
    return '<div class="legend">%s</div>' % sw


def table(headers, rows, right_from=1, caption=None):
    th = "".join("<th%s>%s</th>" % (" class=r" if i >= right_from else "", esc(h))
                 for i, h in enumerate(headers))
    tr = ""
    for r in rows:
        tds = "".join("<td%s>%s</td>" % (" class=r" if i >= right_from else "", c)
                      for i, c in enumerate(r))
        tr += "<tr>%s</tr>" % tds
    cap = "<caption>%s</caption>" % esc(caption) if caption else ""
    return ("<div class=tw><table>%s<thead><tr>%s</tr></thead><tbody>%s</tbody></table></div>"
            % (cap, th, tr))


def nice_ticks(vmax, n=5, vmin=0.0):
    """Return ``(ticks, top)`` -- a short ascending tick list covering vmax."""
    if vmax <= vmin:
        return [vmin, vmin + 1], vmin + 1
    raw = (vmax - vmin) / n
    mag = 10 ** math.floor(math.log10(raw)) if raw > 0 else 1.0
    step = 10 * mag
    for m in (1, 2, 2.5, 5, 10):
        if raw <= m * mag:
            step = m * mag
            break
    top = math.ceil(vmax / step) * step
    bot = math.floor(vmin / step) * step
    k = int(round((top - bot) / step))
    return [bot + step * i for i in range(k + 1)], top
