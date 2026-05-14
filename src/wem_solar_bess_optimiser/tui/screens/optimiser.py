"""Optimiser screen. SPEC §8.1#7."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static


class OptimiserScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Optimiser (sweep)", id="title")
        yield Label("Solar kW range (min,max,step):")
        yield Input(value="0,500,50", id="solar-range")
        yield Label("BESS kWh range (min,max,step):")
        yield Input(value="0,1000,50", id="bess-range")
        yield Label("Dispatch (rule / lp):")
        yield Input(value="rule", id="disp")
        yield Static("Press Enter to estimate config count. Run not wired in this stub.", id="hint")
        yield Footer()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        def _count(text: str) -> int:
            try:
                lo, hi, step = (float(x) for x in text.split(","))
                return int((hi - lo) / step) + 1
            except Exception:
                return 0
        n = _count(self.query_one("#solar-range", Input).value) * _count(
            self.query_one("#bess-range", Input).value
        )
        self.query_one("#hint", Static).update(
            f"≈ {n} configurations to evaluate."
        )
