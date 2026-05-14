"""Standalone TUI: compute the full WEM grid-import cost stack for a load profile.

Run from the shell as ``wem-cost-stack`` (entry point in ``pyproject.toml``).

Inputs (editable on screen):
  * Load CSV — generic Interval_Start/kWh CSV, ≥12 months at 30-min cadence.
  * Cost-stack YAML — defaults to the vendored template.
  * Tariff code (Western Power) — default RT5.
  * TNI, voltage, assumed power factor — passed through to the calculator.

Output:
  * Per-component table: $ for the period, ``$/kWh`` average, ``%`` of total.
  * Total row.
  * Methodology summary (IRCR mode + per-FY network details).
"""
from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pandas as pd
from textual.app import App, ComposeResult
from textual.binding import Binding
from textual.containers import Horizontal, Vertical, VerticalScroll
from textual.screen import Screen
from textual.widgets import (
    Button,
    DataTable,
    Footer,
    Header,
    Input,
    Label,
    Static,
)

from ..cost_stack.stack import compute_cost_stack
from ..cost_stack.tariff_selection import (
    TariffSelectionResult,
    select_cheapest_tariff,
)
from ..cost_stack.yaml_loader import load_cost_stack
from ..domain.types import SiteStandingData
from ..io.timeseries import (
    check_coverage,
    load_csv,
    select_most_recent_12_months,
)
from ..utils.intervals import fy_end_for

_DEFAULT_TEMPLATE = (
    Path(__file__).resolve().parent.parent / "data" / "cost_stack_template.yaml"
)


@dataclass
class _Inputs:
    load_csv: str = ""
    yaml_path: str = str(_DEFAULT_TEMPLATE)
    tariff: str = "auto"
    tni: str = "WMUR"
    voltage: str = "LV"
    power_factor: str = "0.9"
    exclude_demand_tariffs: bool = False


class CostStackScreen(Screen):
    """Single-screen calculator."""

    CSS = """
    Screen { layout: vertical; }
    #inputs { height: auto; padding: 1 1; border: round $accent; }
    #inputs Label { width: 22; }
    #inputs Input { width: 1fr; }
    #status { height: 3; padding: 0 1; }
    #results { height: 1fr; }
    DataTable { height: auto; }
    """

    BINDINGS = [
        Binding("ctrl+r", "compute", "Compute"),
        Binding("q", "quit", "Quit"),
    ]

    def __init__(self, initial: _Inputs) -> None:
        super().__init__()
        self._initial = initial

    def compose(self) -> ComposeResult:  # noqa: D401
        yield Header(show_clock=True)
        with Vertical(id="inputs"):
            yield Static("WEM grid-import cost stack", id="title")
            with Horizontal():
                yield Label("Load CSV:")
                yield Input(value=self._initial.load_csv, id="load-csv",
                            placeholder="path/to/load.csv")
            with Horizontal():
                yield Label("Cost-stack YAML:")
                yield Input(value=self._initial.yaml_path, id="yaml-path")
            with Horizontal():
                yield Label("Tariff:")
                yield Input(value=self._initial.tariff, id="tariff")
                yield Label("TNI:")
                yield Input(value=self._initial.tni, id="tni")
            with Horizontal():
                yield Label("Voltage (LV/HV):")
                yield Input(value=self._initial.voltage, id="voltage")
                yield Label("Power factor:")
                yield Input(value=self._initial.power_factor, id="pf")
            with Horizontal():
                yield Button("Compute  [Ctrl-R]", id="compute-btn", variant="primary")
        yield Static("", id="status")
        with VerticalScroll(id="results"):
            yield DataTable(id="components")
            yield Static("", id="methodology")
        yield Footer()

    def on_mount(self) -> None:
        t = self.query_one("#components", DataTable)
        t.add_columns("Component", "Annual $ (AUD)", "Avg $/kWh", "% of total")

    # ------------------------------------------------------------------ action
    def action_compute(self) -> None:
        self._compute()

    def on_button_pressed(self, event: Button.Pressed) -> None:
        if event.button.id == "compute-btn":
            self._compute()

    # ------------------------------------------------------------------ core
    def _read_inputs(self) -> _Inputs:
        q = self.query_one
        return _Inputs(
            load_csv=q("#load-csv", Input).value.strip(),
            yaml_path=q("#yaml-path", Input).value.strip(),
            tariff=q("#tariff", Input).value.strip() or "RT36",
            tni=q("#tni", Input).value.strip() or "WMUR",
            voltage=q("#voltage", Input).value.strip() or "LV",
            power_factor=q("#pf", Input).value.strip() or "0.9",
        )

    def _set_status(self, msg: str, ok: bool = True) -> None:
        s = self.query_one("#status", Static)
        s.update(f"[green]{msg}[/green]" if ok else f"[red]{msg}[/red]")

    def _compute(self) -> None:
        inp = self._read_inputs()
        if not inp.load_csv:
            self._set_status("Load CSV path is required.", ok=False)
            return
        try:
            pf = float(inp.power_factor)
        except ValueError:
            self._set_status(f"Power factor must be numeric: {inp.power_factor!r}", ok=False)
            return
        if inp.voltage not in ("LV", "HV"):
            self._set_status(f"Voltage must be LV or HV, got {inp.voltage!r}", ok=False)
            return
        try:
            df = load_csv(inp.load_csv)
            check_coverage(df)
            df = select_most_recent_12_months(df)
            load = df["kWh"]
            cost_inputs = load_cost_stack(inp.yaml_path)
            tariff_input = inp.tariff.strip().lower()
            site_tariff = inp.tariff if tariff_input not in ("", "auto") else "RT36"
            site = SiteStandingData(
                tni=inp.tni, voltage=inp.voltage,
                current_tariff=site_tariff, assumed_power_factor=pf,
            )
            chosen = site_tariff
            selection: TariffSelectionResult | None = None
            if tariff_input in ("", "auto"):
                fy_end = fy_end_for(load.index[0])
                selection = select_cheapest_tariff(
                    load, site, fy_end=fy_end,
                    exclude_demand_tariffs=inp.exclude_demand_tariffs,
                )
                chosen = selection.chosen
            res = compute_cost_stack(load, site, cost_inputs, tariff=chosen)
        except Exception as exc:  # surface concrete errors to the user
            self._set_status(f"Error: {type(exc).__name__}: {exc}", ok=False)
            return

        total_kwh = float(load.sum())
        rows = build_component_rows(res, total_kwh)
        self._populate_table(rows)
        meth = format_methodology(res, chosen, selection)
        self.query_one("#methodology", Static).update(meth)
        days = (load.index.max() - load.index.min()).days + 1
        suffix = ""
        if selection:
            suffix = f"  Auto-selected tariff: [b]{chosen}[/b]."
        self._set_status(
            f"Computed: {total_kwh/1000:,.1f} MWh load over "
            f"{days:,} days ({len(load):,} intervals).{suffix}"
        )

    def _populate_table(self, rows: list[tuple[str, float, float, float]]) -> None:
        t = self.query_one("#components", DataTable)
        t.clear()
        for name, amount, per_kwh, pct in rows:
            t.add_row(
                name,
                f"${amount:>14,.0f}",
                f"${per_kwh:>8.4f}",
                f"{pct:>6.1f}%",
            )


# ----------------------------------------------------------------------------
# Pure helpers (testable without spinning up the Textual app)
# ----------------------------------------------------------------------------


def build_component_rows(res, total_kwh: float) -> list[tuple[str, float, float, float]]:
    """Return ``[(name, annual_$, avg_$_per_kWh, pct_of_total)]`` ending with TOTAL.

    The volumetric components (energy, LGC, STC, ESS, market fees, renewable
    product) are reported *after* the DLF×TLF losses uplift has been applied —
    that uplift is therefore **not** a standalone row; it's already inside each
    affected component. Export revenue is shown as a negative entry, so the
    sum of the rows matches ``res.total_aud`` exactly.
    """
    components: list[tuple[str, float]] = [
        ("Energy", res.energy_aud),
        ("Greenpower", res.renewable_product_aud),
        ("Network", res.network_aud),
        ("Mandatory LGC", res.lgc_aud),
        ("Mandatory STC", res.stc_aud),
        ("Reserve capacity", res.ircr_aud),
        ("AEMO essential system services (ancillary services)", res.ess_aud),
        ("Market fees", res.market_fees_aud),
        ("Export revenue (−)", -res.export_revenue_aud),
    ]
    total = res.total_aud
    safe_kwh = max(total_kwh, 1e-9)
    safe_total = abs(total) if total != 0 else 1.0
    rows: list[tuple[str, float, float, float]] = []
    for name, amount in components:
        per_kwh = amount / safe_kwh
        pct = 100.0 * amount / safe_total
        rows.append((name, amount, per_kwh, pct))
    rows.append(("TOTAL", total, total / safe_kwh, 100.0))
    return rows


def format_methodology(res, chosen_tariff: str = "", selection=None) -> str:
    """Render methodology + tariff-selection block as Rich markup."""
    meth = res.methodology or {}
    ircr = meth.get("ircr", {})
    net = meth.get("network_per_fy", [])
    lines: list[str] = ["[b]Methodology[/b]"]
    if chosen_tariff:
        lines.append(f"  Network tariff: [b]{chosen_tariff}[/b]")
    if ircr:
        lines.append(f"  IRCR mode: {ircr.get('mode', '—')}")
        by_year = ircr.get("by_cap_year", {})
        for cap, info in sorted(by_year.items()):
            ircr_mw = (
                info.get("median_mw", 0)
                * info.get("tdl", 1.0)
                * info.get("total", 1.0)
                * (1.0 + info.get("srcc_pct", 0.0) / 100.0)
            )
            lines.append(
                f"    Cap year {cap}: median peak {info.get('median_mw', 0):.3f} MW, "
                f"capacity-adjusted {ircr_mw:.3f} MW, "
                f"annual cost ${info.get('annual_cost_aud', 0):,.0f}"
            )
    if net:
        lines.append("  Network per FY:")
        for entry in net:
            tag = " [yellow](fallback escalation)[/yellow]" if entry.get("fallback") else ""
            lines.append(
                f"    FY{entry['fy_end']}: ${entry['total_aud']:,.0f}{tag}"
            )
    if selection is not None:
        ls = selection.load_summary
        lines.append("")
        lines.append("[b]Tariff auto-selection[/b]")
        lines.append(
            f"  Load: {ls.annual_mwh:,.1f} MWh/yr, peak {ls.peak_kw:,.0f} kW = {ls.peak_kva:,.0f} kVA"
        )
        priced = [c for c in selection.candidates if c.annual_aud is not None]
        priced.sort(key=lambda c: c.annual_aud)
        for c in priced:
            tag = "  [green]← cheapest[/green]" if c.code == selection.chosen else ""
            lines.append(f"    {c.code:>5}: ${c.annual_aud:>10,.0f}/yr{tag}")
        skipped = [c for c in selection.candidates if c.annual_aud is None]
        if skipped:
            lines.append("  Skipped:")
            for c in skipped[:10]:
                lines.append(f"    {c.code:>5}: {c.reason}")
            if len(skipped) > 10:
                lines.append(f"    … and {len(skipped) - 10} more")
    return "\n".join(lines)


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


class CostStackApp(App):
    TITLE = "wem-cost-stack"
    SUB_TITLE = "Grid-import cost stack calculator"

    def __init__(self, initial: _Inputs | None = None) -> None:
        super().__init__()
        self._initial = initial or _Inputs()

    def on_mount(self) -> None:
        self.push_screen(CostStackScreen(self._initial))


def _parse_cli(argv: list[str] | None = None) -> _Inputs:
    import argparse

    ap = argparse.ArgumentParser(description="WEM grid-import cost stack TUI")
    ap.add_argument("load_csv", nargs="?", default="", help="path to load CSV")
    ap.add_argument("--yaml", default=str(_DEFAULT_TEMPLATE), help="cost stack YAML")
    ap.add_argument("--tariff", default="RT36")
    ap.add_argument("--tni", default="WMUR")
    ap.add_argument("--voltage", default="LV", choices=["LV", "HV"])
    ap.add_argument("--pf", default="0.9", help="assumed power factor")
    ap.add_argument(
        "--no-demand-tariffs",
        action="store_true",
        help="exclude tariffs that bill metered or contract demand when auto-selecting",
    )
    args = ap.parse_args(argv)
    return _Inputs(
        load_csv=args.load_csv,
        yaml_path=args.yaml,
        tariff=args.tariff,
        tni=args.tni,
        voltage=args.voltage,
        power_factor=args.pf,
        exclude_demand_tariffs=args.no_demand_tariffs,
    )


def main(argv: list[str] | None = None) -> int:
    initial = _parse_cli(argv)
    CostStackApp(initial).run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
