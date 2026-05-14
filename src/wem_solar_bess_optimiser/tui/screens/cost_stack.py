"""Cost stack (YAML) screen. SPEC §8.1#5."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static

from ...cost_stack.yaml_loader import load_cost_stack


_DEFAULT_TEMPLATE = (
    Path(__file__).resolve().parent.parent.parent / "data" / "cost_stack_template.yaml"
)


class CostStackScreen(Screen):
    BINDINGS = [
        ("escape", "app.pop_screen", "Back"),
        ("ctrl+e", "open_yaml_editor", "Open in YAML editor"),
        ("ctrl+r", "reload", "Reload YAML"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Cost stack (YAML-driven)", id="title")
        yield Label("Path to cost-stack YAML:")
        path = self.app.project_state.get("cost_stack_yaml") or str(_DEFAULT_TEMPLATE)
        yield Input(value=path, id="yaml-path")
        yield Static("", id="yaml-status")
        yield Static("Press Ctrl-E to open the YAML editor. Ctrl-R to reload.", id="hint")
        yield Footer()

    def action_reload(self) -> None:
        path = self.query_one("#yaml-path", Input).value
        status = self.query_one("#yaml-status", Static)
        try:
            inputs = load_cost_stack(path)
            self.app.project_state["cost_inputs"] = inputs
            self.app.project_state["cost_stack_yaml"] = path
            status.update(f"[green]Loaded[/green] {path}")
        except Exception as exc:
            status.update(f"[red]Error:[/red] {exc}")

    def action_open_yaml_editor(self) -> None:
        path = self.query_one("#yaml-path", Input).value
        # Spawn wem-yaml-editor subprocess (suspends our app)
        with self.app.suspend():
            subprocess.run([sys.executable, "-m", "wem_solar_bess_optimiser.tui_yaml.app", path], check=False)
        # On return, reload the YAML
        self.action_reload()
