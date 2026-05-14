"""Load input screen. SPEC §8.1#2."""
from __future__ import annotations

from pathlib import Path

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static

from ...io.timeseries import check_coverage, load_csv, select_most_recent_12_months


class LoadInputScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Load profile input", id="title")
        yield Label("Path to CSV (or NEM12 .dat):")
        yield Input(placeholder="/path/to/load.csv", id="load-path")
        yield Static("(Press Enter to attempt to load.)", id="hint")
        yield Static("", id="status")
        yield Footer()

    def on_input_submitted(self, event: Input.Submitted) -> None:
        path = Path(event.value.strip())
        status = self.query_one("#status", Static)
        if not path.exists():
            status.update(f"[red]File not found:[/red] {path}")
            return
        try:
            df = load_csv(path)
            try:
                check_coverage(df)
                df_sel = select_most_recent_12_months(df)
            except ValueError as exc:
                status.update(f"[red]{exc}[/red]")
                return
            self.app.project_state["load_df"] = df_sel
            self.app.project_state["load_path"] = str(path)
            status.update(
                f"[green]Loaded[/green] {len(df_sel):,} intervals "
                f"({df_sel.index.min()} → {df_sel.index.max()})"
            )
        except Exception as exc:
            status.update(f"[red]Error:[/red] {exc}")
