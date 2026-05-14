"""Site & tariff screen. SPEC §8.1#3."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static


class SiteScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Site & tariff", id="title")
        yield Label("TNI:")
        yield Input(value="WMUR", id="tni")
        yield Label("Current tariff (RT4, RT5, RT19, ...):")
        yield Input(value="RT36", id="tariff")
        yield Label("Voltage (LV / HV):")
        yield Input(value="LV", id="voltage")
        yield Static("(Saved to project state on Enter.)", id="hint")
        yield Footer()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        ps = self.app.project_state
        ps["site"] = {
            "tni": self.query_one("#tni", Input).value,
            "current_tariff": self.query_one("#tariff", Input).value,
            "voltage": self.query_one("#voltage", Input).value,
        }
