"""Interactive TUI: pick the lowest-cost eligible Western Power network tariff.

Ingests an interval-data load profile — **NEM12** (``.dat``/``.nem12``, or the
``.csv``-extensioned NEM12 that billing portals emit) *or* a generic timeseries
CSV (``Interval_Start,kWh``) — then computes the annual network cost for every
eligible non-residential tariff and reports the cheapest.

The heavy lifting is the package's own, production-tested code:
  * ingestion + 12-month validation: ``api.load_profile`` (NEM12 **and** CSV);
  * eligibility + cheapest-tariff search: ``cost_stack.select_cheapest_tariff``.
This module is just an interactive front-end (a single Textual form) plus a
headless ``--print`` mode for scripting/CI.

Run from the repo root::

    python scripts/select_tariff.py                       # fully interactive
    python scripts/select_tariff.py inputs/load.csv       # pre-fill the path
    python scripts/select_tariff.py --print FILE          # headless, prints table

CLI flags pre-fill the form; any value not passed is edited on screen and
recomputed with Ctrl-R.
"""
from __future__ import annotations

import argparse
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

# --- bootstrap: make the package importable when run as a loose script -------
ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

import pandas as pd  # noqa: E402

from wem_solar_bess_optimiser.api import load_profile  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.tariff_selection import (  # noqa: E402
    TariffSelectionResult,
    select_cheapest_tariff,
)
from wem_solar_bess_optimiser.domain.types import SiteStandingData  # noqa: E402
from wem_solar_bess_optimiser.utils.intervals import fy_end_for  # noqa: E402


# ----------------------------------------------------------------------------
# Inputs
# ----------------------------------------------------------------------------


@dataclass
class _Inputs:
    """Form state. Text fields are strings (parsed in ``run_selection``)."""

    load: str = ""
    nmi: str = ""
    voltage: str = "LV"
    power_factor: str = "0.9"
    tni: str = "WMUR"
    distance_km: str = "0.0"
    cmd_kva: str = ""
    fy_end: str = ""
    include_rt5_rt6: bool = True
    exclude_demand_tariffs: bool = False


# ----------------------------------------------------------------------------
# Pure helpers (no Textual — unit/headless testable)
# ----------------------------------------------------------------------------


def _parse_float(s: str, name: str) -> float:
    try:
        return float(s)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be numeric, got {s!r}") from None


def _opt_float(s: str, name: str) -> Optional[float]:
    s = (s or "").strip()
    return _parse_float(s, name) if s else None


def _opt_int(s: str, name: str) -> Optional[int]:
    s = (s or "").strip()
    if not s:
        return None
    try:
        return int(s)
    except ValueError:
        raise ValueError(f"{name} must be a whole number, got {s!r}") from None


def run_selection(inp: _Inputs) -> tuple[pd.Series, TariffSelectionResult]:
    """Ingest the profile and run the cheapest-tariff search.

    Raises ``ValueError`` with a human-readable message on bad input, or lets
    the loader's own exceptions (missing file, <12 months, unknown NMI) surface.
    Returns the loaded 30-min kWh Series (with ``.attrs`` provenance) and the
    selection result.
    """
    if not inp.load.strip():
        raise ValueError("Load file path is required.")
    pf = _parse_float(inp.power_factor, "Power factor")
    if not 0 < pf <= 1:
        raise ValueError(f"Power factor must be in (0, 1], got {pf}")
    if inp.voltage not in ("LV", "HV"):
        raise ValueError(f"Voltage must be LV or HV, got {inp.voltage!r}")
    distance_km = _opt_float(inp.distance_km, "Distance to substation") or 0.0
    if distance_km < 0:
        raise ValueError(f"Distance to substation must be >= 0, got {distance_km}")
    cmd_kva = _opt_float(inp.cmd_kva, "Contract max demand")
    if cmd_kva is not None and cmd_kva < 0:
        raise ValueError(f"Contract max demand must be >= 0, got {cmd_kva}")
    fy_override = _opt_int(inp.fy_end, "FY end")

    # Accepts BOTH NEM12 and timeseries CSV (content-sniffed, not by extension).
    series = load_profile(inp.load.strip(), nmi=inp.nmi.strip() or None)

    site = SiteStandingData(
        tni=inp.tni.strip() or "WMUR",
        voltage=inp.voltage,
        assumed_power_factor=pf,
        distance_to_substation_km=distance_km,
        cmd_kVA=cmd_kva,
    )
    fy_end = fy_override if fy_override is not None else fy_end_for(series.index[-1])
    result = select_cheapest_tariff(
        series,
        site,
        fy_end=fy_end,
        exclude_demand_tariffs=inp.exclude_demand_tariffs,
        include_rt5_rt6=inp.include_rt5_rt6,
    )
    return series, result


def _chosen_cost(result: TariffSelectionResult) -> Optional[float]:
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
    cost = _chosen_cost(result)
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


def multi_nmi_note(series: pd.Series, chosen_nmi_field: str) -> str:
    """Hint when a NEM12 has several NMIs and the user didn't pick one."""
    nmis = series.attrs.get("available_nmis") or []
    if len(nmis) > 1 and not chosen_nmi_field.strip():
        used = series.attrs.get("nmi")
        return f"NEM12 contains NMIs {nmis}; used {used}. Set the NMI field to switch."
    return ""


def _print_report(
    series: pd.Series, result: TariffSelectionResult, nmi: str = "",
) -> None:
    headline, detail = format_summary(series, result)
    note = multi_nmi_note(series, nmi)
    print(headline)
    print(detail)
    if note:
        print(note)
    print()
    print(f"{'Tariff':<8}{'Eligible':<10}{'Annual $ (AUD)':>16}  Note")
    print("-" * 52)
    for tariff, eligible, annual, note_col in build_candidate_rows(result):
        print(f"{tariff:<8}{eligible:<10}{annual:>16}  {note_col}")


# ----------------------------------------------------------------------------
# Textual form
# ----------------------------------------------------------------------------


def _build_app(initial: _Inputs):
    """Construct the Textual app lazily so ``--print`` needs no TTY/textual import."""
    from textual.app import App, ComposeResult
    from textual.binding import Binding
    from textual.containers import Horizontal, Vertical, VerticalScroll
    from textual.screen import Screen
    from textual.widgets import (
        Button,
        Checkbox,
        DataTable,
        Footer,
        Header,
        Input,
        Label,
        Static,
    )

    class TariffSelectScreen(Screen):
        """Single-screen cheapest-tariff selector."""

        CSS = """
        Screen { layout: vertical; }
        #inputs { height: auto; padding: 1 1; border: round $accent; }
        #inputs Label { width: 26; }
        #inputs Input { width: 1fr; }
        #status { height: auto; min-height: 3; padding: 0 1; }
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

        def compose(self) -> ComposeResult:
            yield Header(show_clock=True)
            with Vertical(id="inputs"):
                yield Static("Select cheapest eligible network tariff", id="title")
                with Horizontal():
                    yield Label("Load file (NEM12 or CSV):")
                    yield Input(value=self._initial.load, id="load",
                                placeholder="path/to/load.csv or .dat")
                with Horizontal():
                    yield Label("NMI (NEM12 multi-NMI):")
                    yield Input(value=self._initial.nmi, id="nmi",
                                placeholder="optional")
                    yield Label("FY end:")
                    yield Input(value=self._initial.fy_end, id="fy",
                                placeholder="auto")
                with Horizontal():
                    yield Label("Voltage (LV/HV):")
                    yield Input(value=self._initial.voltage, id="voltage")
                    yield Label("Power factor:")
                    yield Input(value=self._initial.power_factor, id="pf")
                with Horizontal():
                    yield Label("TNI:")
                    yield Input(value=self._initial.tni, id="tni")
                    yield Label("Dist. to substation (km):")
                    yield Input(value=self._initial.distance_km, id="dist")
                with Horizontal():
                    yield Label("Contract max demand (kVA):")
                    yield Input(value=self._initial.cmd_kva, id="cmd",
                                placeholder="optional")
                with Horizontal():
                    yield Checkbox("Include RT5/RT6 metered-demand tariffs",
                                   value=self._initial.include_rt5_rt6, id="rt56")
                    yield Checkbox("Energy-only (exclude demand tariffs)",
                                   value=self._initial.exclude_demand_tariffs,
                                   id="energy-only")
                with Horizontal():
                    yield Button("Compute  [Ctrl-R]", id="compute-btn",
                                 variant="primary")
            yield Static("", id="status")
            with VerticalScroll(id="results"):
                yield DataTable(id="candidates")
            yield Footer()

        def on_mount(self) -> None:
            t = self.query_one("#candidates", DataTable)
            t.add_columns("Tariff", "Eligible", "Annual $ (AUD)", "Note")

        def action_compute(self) -> None:
            self._compute()

        def on_button_pressed(self, event: Button.Pressed) -> None:
            if event.button.id == "compute-btn":
                self._compute()

        def _read_inputs(self) -> _Inputs:
            q = self.query_one
            return _Inputs(
                load=q("#load", Input).value.strip(),
                nmi=q("#nmi", Input).value.strip(),
                voltage=q("#voltage", Input).value.strip() or "LV",
                power_factor=q("#pf", Input).value.strip() or "0.9",
                tni=q("#tni", Input).value.strip() or "WMUR",
                distance_km=q("#dist", Input).value.strip() or "0.0",
                cmd_kva=q("#cmd", Input).value.strip(),
                fy_end=q("#fy", Input).value.strip(),
                include_rt5_rt6=q("#rt56", Checkbox).value,
                exclude_demand_tariffs=q("#energy-only", Checkbox).value,
            )

        def _set_status(self, markup: str, ok: bool = True) -> None:
            colour = "green" if ok else "red"
            self.query_one("#status", Static).update(f"[{colour}]{markup}[/{colour}]")

        def _populate_table(self, rows: list[tuple[str, str, str, str]]) -> None:
            t = self.query_one("#candidates", DataTable)
            t.clear()
            for tariff, eligible, annual, note in rows:
                t.add_row(tariff, eligible, annual, note)

        def _compute(self) -> None:
            inp = self._read_inputs()
            try:
                series, result = run_selection(inp)
            except Exception as exc:  # surface concrete errors to the user
                self._set_status(f"Error: {type(exc).__name__}: {exc}", ok=False)
                return
            self._populate_table(build_candidate_rows(result))
            headline, detail = format_summary(series, result)
            note = multi_nmi_note(series, inp.nmi)
            msg = f"{headline}\n{detail}"
            if note:
                msg += f"\n[yellow]{note}[/yellow]"
            # Success only when a real, priced tariff was found — a bare fallback
            # code with no cost is not a win.
            self._set_status(msg, ok=_chosen_cost(result) is not None)

    class TariffSelectApp(App):
        TITLE = "wem-select-tariff"
        SUB_TITLE = "Lowest-cost eligible network tariff"

        def __init__(self, initial: _Inputs) -> None:
            super().__init__()
            self._initial = initial

        def on_mount(self) -> None:
            self.push_screen(TariffSelectScreen(self._initial))

    return TariffSelectApp(initial)


# ----------------------------------------------------------------------------
# Entry point
# ----------------------------------------------------------------------------


def _parse_cli(argv: list[str] | None = None) -> tuple[_Inputs, bool]:
    ap = argparse.ArgumentParser(
        description="Pick the lowest-cost eligible WP network tariff for a load profile.",
    )
    ap.add_argument("load", nargs="?", default="",
                    help="interval-data file (NEM12 .dat/.nem12/.csv, or timeseries CSV)")
    ap.add_argument("--nmi", default="", help="NMI to use for a multi-NMI NEM12 file")
    ap.add_argument("--voltage", default="LV", choices=["LV", "HV"])
    ap.add_argument("--pf", default="0.9", help="assumed power factor (default 0.9)")
    ap.add_argument("--tni", default="WMUR", help="Transmission Node Identifier")
    ap.add_argument("--distance-km", default="0.0",
                    help="distance to substation, km (demand-length charge)")
    ap.add_argument("--cmd-kva", default="", help="contract max demand, kVA (optional)")
    ap.add_argument("--fy-end", default="",
                    help="financial-year end override (default: FY of latest interval)")
    ap.add_argument("--rt5-rt6", action=argparse.BooleanOptionalAction, default=True,
                    help="include RT5/RT6 metered-demand tariffs (default: on)")
    ap.add_argument("--energy-only", action="store_true",
                    help="exclude tariffs that bill metered or contract demand")
    ap.add_argument("--print", dest="print_only", action="store_true",
                    help="run headlessly and print the result (no TUI)")
    args = ap.parse_args(argv)
    inp = _Inputs(
        load=args.load,
        nmi=args.nmi,
        voltage=args.voltage,
        power_factor=args.pf,
        tni=args.tni,
        distance_km=args.distance_km,
        cmd_kva=args.cmd_kva,
        fy_end=args.fy_end,
        include_rt5_rt6=args.rt5_rt6,
        exclude_demand_tariffs=args.energy_only,
    )
    return inp, args.print_only


def main(argv: list[str] | None = None) -> int:
    inp, print_only = _parse_cli(argv)
    if print_only:
        # Windows consoles default to cp1252; don't let a stray glyph crash output.
        try:
            sys.stdout.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
        try:
            series, result = run_selection(inp)
        except Exception as exc:  # noqa: BLE001
            print(f"Error: {type(exc).__name__}: {exc}", file=sys.stderr)
            return 1
        _print_report(series, result, nmi=inp.nmi)
        return 0
    _build_app(inp).run()
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
