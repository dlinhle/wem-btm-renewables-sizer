"""Results screen. SPEC §8.1#8."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import DataTable, Footer, Header, Static


class ResultsScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Results — top configs", id="title")
        yield DataTable(id="config-table")
        yield Static("(Run a sweep from the Optimiser screen first.)", id="hint")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#config-table", DataTable)
        table.add_columns("Solar kW", "BESS kWh", "NPV $", "IRR %", "Payback yr", "Renewable %")
        result = self.app.project_state.get("sweep_result")
        if not result:
            return
        for cfg in result.configs[:20]:
            table.add_row(
                f"{cfg.year1.solar.dc_kw:.0f}",
                f"{cfg.year1.bess.energy_kwh:.0f}",
                f"{cfg.npv_aud:,.0f}",
                f"{(cfg.irr or 0) * 100:.1f}",
                f"{cfg.payback_years or 0:.1f}",
                f"{cfg.year1.renewable_penetration_year1:.1f}",
            )
