"""Home screen. SPEC §8.1#1."""
from __future__ import annotations

import subprocess
import sys
from pathlib import Path

from textual.app import ComposeResult
from textual.containers import Vertical
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, ListItem, ListView, Static

from ... import ACTIVE_FY_PRICE_LIST


class HomeScreen(Screen):
    BINDINGS = [
        ("l", "go('load')", "Load profile"),
        ("s", "go('site')", "Site & tariff"),
        ("v", "go('solar')", "Solar"),
        ("c", "go('cost')", "Cost stack"),
        ("e", "go('bess')", "BESS"),
        ("o", "go('opt')", "Optimiser"),
        ("r", "go('results')", "Results"),
        ("b", "batch", "Batch run"),
        ("q", "quit", "Quit"),
    ]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static(
            f"WEM Solar+BESS Optimiser\n"
            f"Active network price list: Western Power {ACTIVE_FY_PRICE_LIST}\n\n"
            f"Use the keyboard shortcuts below to navigate screens.\n",
            id="home-banner",
        )
        yield ListView(
            ListItem(Label("L — Load input")),
            ListItem(Label("S — Site & tariff")),
            ListItem(Label("V — Solar input")),
            ListItem(Label("C — Cost stack (YAML)")),
            ListItem(Label("E — BESS config")),
            ListItem(Label("O — Optimiser")),
            ListItem(Label("R — Results")),
            ListItem(Label("B — Batch run (iterate batch_inputs/)")),
            ListItem(Label("Q — Quit")),
        )
        yield Static("", id="home-status")
        yield Footer()

    def action_go(self, target: str) -> None:
        # Reused by the main app's screen router
        self.app.push_screen(target)

    def action_batch(self) -> None:
        """Prompt the user, then spawn `wem-sizer batch` for batch_inputs/."""
        self.app.push_screen(BatchPromptScreen())


class BatchPromptScreen(Screen):
    """Modal-ish screen asking for a batch name + confirming the run."""

    BINDINGS = [
        ("escape", "app.pop_screen", "Cancel"),
        ("ctrl+r", "run", "Run batch"),
    ]

    def compose(self) -> ComposeResult:  # noqa: D401
        yield Header()
        yield Static(
            "Batch run\n"
            "---------\n"
            "Iterates over every project subdirectory in `batch_inputs/`. Each\n"
            "subfolder must contain a NEM12 (.dat / .nem12) or CSV load file.\n\n"
            "Outputs land in `batch_outputs/<YYYYMMDD-HHMMSS>_<batch_name>/`,\n"
            "with a cross-project HTML + PDF summary at the root of that folder.\n",
            id="batch-blurb",
        )
        yield Label("Batch name (blank = random adjective-animal):")
        yield Input(value="", id="batch-name", placeholder="e.g. spring-portfolio")
        yield Label("Solar kW range (min,max,step):")
        yield Input(value="0,500,50", id="batch-solar")
        yield Label("BESS kWh range (min,max,step):")
        yield Input(value="0,500,50", id="batch-bess")
        yield Label("Project life (years):")
        yield Input(value="20", id="batch-life")
        yield Static("Press Ctrl-R to start the batch. Esc to cancel.", id="batch-hint")
        yield Static("", id="batch-status")
        yield Footer()

    def action_run(self) -> None:
        name = self.query_one("#batch-name", Input).value.strip()
        solar = self.query_one("#batch-solar", Input).value.strip()
        bess = self.query_one("#batch-bess", Input).value.strip()
        life = self.query_one("#batch-life", Input).value.strip() or "20"
        status = self.query_one("#batch-status", Static)

        def _parse_range(s: str) -> list[str]:
            return [p.strip() for p in s.split(",") if p.strip()]

        sr = _parse_range(solar)
        br = _parse_range(bess)
        if len(sr) != 3 or len(br) != 3:
            status.update("[red]Ranges must be three comma-separated numbers (min,max,step).[/red]")
            return

        cmd: list[str] = [
            sys.executable, "-m", "wem_solar_bess_optimiser.cli", "batch",
            "--solar-kw-range", sr[0], sr[1], sr[2],
            "--bess-kwh-range", br[0], br[1], br[2],
            "--project-life-years", life,
        ]
        if name:
            cmd += ["--name", name]
        status.update(f"[yellow]Running batch (this can take a while)…[/yellow]")
        with self.app.suspend():
            result = subprocess.run(cmd, check=False)
        if result.returncode == 0:
            status.update("[green]Batch complete. See batch_outputs/.[/green]")
        else:
            status.update(
                f"[red]Batch exited {result.returncode}. Check batch_outputs/ for "
                f"the partial run and per-project error files.[/red]"
            )
