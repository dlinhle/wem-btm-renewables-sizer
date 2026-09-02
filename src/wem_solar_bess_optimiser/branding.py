"""Canonical brand palette — the single source of truth for all colour.

Every consumer derives its colours from here so the identity can never
drift between surfaces:

- the web app's CSS custom properties (``/static/tokens.css`` is rendered
  from :func:`tokens_css` at startup),
- the standalone HTML reports and inline SVG charts (``io/exporters.py``),
- the xlsx / PDF exports (openpyxl + reportlab want bare ``RRGGBB``; use
  :func:`hex6`).

Identity: deep teal (renewable/grid) with a solar-amber accent, on a
slate neutral scale. Reports are light-theme only; the web app also has
a dark theme derived from the same hues.
"""

from __future__ import annotations

# ---------------------------------------------------------------------------
# Core identity (light surfaces — also the report palette)
# ---------------------------------------------------------------------------

BRAND = "#0F766E"          # deep teal — primary actions, headings, links
BRAND_STRONG = "#134E4A"   # darkest teal — header/nav gradient end
BRAND_LIGHT = "#0D9488"    # hover states, secondary emphasis
BRAND_BG = "#F0FDFA"       # tinted background: table heads, chips, callouts
ACCENT = "#D97706"         # solar amber — highlights, chart secondary series

INK = "#0F172A"            # primary text
MUTED = "#64748B"          # secondary text
LINE = "#E2E8F0"           # hairlines, table borders
SURFACE = "#FFFFFF"        # cards, tables
BG = "#F8FAFC"             # page background

GOOD = "#047857"
GOOD_BG = "#ECFDF5"
BAD = "#B91C1C"
BAD_BG = "#FEF2F2"
WARN = "#92400E"
WARN_BG = "#FFFBEB"

# Chart series (reports + any in-app viz): brand first, then distinct hues.
CHART_SERIES = ("#0F766E", "#D97706", "#334155", "#0284C7", "#7C3AED", "#BE185D")

# The same six hues lifted to the 400 level for dark surfaces. The light ramp
# is unreadable on ``_DARK["bg"]`` beyond the first two entries -- slate-700
# disappears entirely -- and two-series reports have been getting by on
# hand-written ``"#2DD4BF", "#FBBF24"`` literals, which is only tenable while
# those two happen to equal _DARK["brand"] and _DARK["accent"]. A five-series
# stack needs the whole ramp, and it belongs here rather than in a script.
CHART_SERIES_DARK = ("#2DD4BF", "#FBBF24", "#94A3B8", "#38BDF8", "#A78BFA", "#F472B6")


def hex6(value: str) -> str:
    """``#RRGGBB`` → ``RRGGBB`` for openpyxl fills / reportlab-adjacent APIs."""
    return value.lstrip("#").upper()


# ---------------------------------------------------------------------------
# Web app design tokens (light + dark)
# ---------------------------------------------------------------------------

_LIGHT = {
    "bg": BG,
    "surface": SURFACE,
    "surface-raised": "#FFFFFF",
    "ink": INK,
    "muted": MUTED,
    "line": LINE,
    "brand": BRAND,
    "brand-strong": BRAND_STRONG,
    "brand-light": BRAND_LIGHT,
    "brand-bg": BRAND_BG,
    "brand-ink": "#FFFFFF",       # text on brand-filled elements
    "accent": ACCENT,
    "good": GOOD,
    "good-bg": GOOD_BG,
    "bad": BAD,
    "bad-bg": BAD_BG,
    "warn": WARN,
    "warn-bg": WARN_BG,
    "focus": "#0D9488",
    "shadow": "0 1px 3px rgba(15, 23, 42, 0.07)",
}

_DARK = {
    "bg": "#0B1120",
    "surface": "#111A2C",
    "surface-raised": "#16213A",
    "ink": "#E2E8F0",
    "muted": "#94A3B8",
    "line": "#26334D",
    "brand": "#2DD4BF",           # teal-400 pops on dark
    "brand-strong": "#134E4A",
    "brand-light": "#5EEAD4",
    "brand-bg": "#0C2B29",
    "brand-ink": "#04211F",       # text on brand-filled elements
    "accent": "#FBBF24",
    "good": "#34D399",
    "good-bg": "#052E23",
    "bad": "#F87171",
    "bad-bg": "#3B1214",
    "warn": "#FBBF24",
    "warn-bg": "#33240A",
    "focus": "#2DD4BF",
    "shadow": "0 1px 3px rgba(0, 0, 0, 0.45)",
}

_STATIC = {
    # Non-colour tokens shared by both themes.
    "radius": "8px",
    "radius-sm": "6px",
    "font-sans": ('-apple-system, BlinkMacSystemFont, "Segoe UI Variable", '
                  '"Segoe UI", Roboto, "Helvetica Neue", Arial, sans-serif'),
    "font-mono": "ui-monospace, Consolas, 'Cascadia Mono', monospace",
}


def _block(tokens: dict[str, str], indent: str = "  ") -> str:
    return "\n".join(f"{indent}--{name}: {value};" for name, value in tokens.items())


def tokens_css() -> str:
    """Render the design tokens as CSS. Served as ``/static/tokens.css``.

    Dark theme applies when the user chose it (``data-theme="dark"``) or
    when the OS prefers dark and the user hasn't chosen light.
    """
    dark = _block(_DARK)
    return f"""/* Generated from wem_solar_bess_optimiser.branding — do not edit by hand. */
:root {{
{_block({**_LIGHT, **_STATIC})}
  color-scheme: light;
}}
:root[data-theme="dark"] {{
{dark}
  color-scheme: dark;
}}
@media (prefers-color-scheme: dark) {{
  :root:not([data-theme="light"]) {{
{_block(_DARK, indent="    ")}
    color-scheme: dark;
  }}
}}
"""
