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
        yield Static(
            "Self-funded IRR shown below assumes the customer pays capex. "
            "Open the HTML report for the stage-2 developer overlay "
            "(PPA pricing, dev fee, asset mgt fee, debt/equity, Developer Project IRR).",
            id="explainer",
        )
        yield DataTable(id="config-table")
        yield Static("(Run a sweep from the Optimiser screen first.)", id="hint")
        yield Footer()

    def on_mount(self) -> None:
        table = self.query_one("#config-table", DataTable)
        table.add_columns(
            "Solar kW", "BESS kWh", "NPV $", "Self-funded IRR %",
            "Payback yr", "Renewable %", "Dev. PPA min", "Dev. feasible?",
        )
        result = self.app.project_state.get("sweep_result")
        if not result:
            return
        for cfg in result.configs[:20]:
            dev = getattr(cfg, "developer", None)
            if dev is not None and dev.feasible and dev.ppa_min_per_kwh is not None:
                ppa_min = f"${dev.ppa_min_per_kwh:.4f}/kWh"
                feasible = "Yes"
            elif dev is not None:
                ppa_min = "—"
                feasible = "No"
            else:
                ppa_min = "—"
                feasible = "—"
            table.add_row(
                f"{cfg.year1.solar.dc_kw:.0f}",
                f"{cfg.year1.bess.energy_kwh:.0f}",
                f"{cfg.npv_aud:,.0f}",
                f"{(cfg.irr or 0) * 100:.1f}",
                f"{cfg.payback_years or 0:.1f}",
                f"{cfg.year1.renewable_penetration_year1:.1f}",
                ppa_min,
                feasible,
            )
