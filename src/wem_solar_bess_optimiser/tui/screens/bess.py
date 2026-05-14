"""BESS config screen. SPEC §8.1#6."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static


class BESSScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("BESS configuration", id="title")
        yield Label("Power kW:")
        yield Input(value="100", id="p-kw")
        yield Label("Energy kWh:")
        yield Input(value="200", id="e-kwh")
        yield Label("Dispatch (rule / lp):")
        yield Input(value="rule", id="dispatch")
        yield Footer()
