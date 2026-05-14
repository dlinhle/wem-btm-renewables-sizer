"""Solar input screen. SPEC §8.1#4."""
from __future__ import annotations

from textual.app import ComposeResult
from textual.screen import Screen
from textual.widgets import Footer, Header, Input, Label, Static

from ...solar.profile import (
    list_helioscope_azimuths,
    list_user_solar_profiles,
)


class SolarScreen(Screen):
    BINDINGS = [("escape", "app.pop_screen", "Back")]

    def compose(self) -> ComposeResult:
        yield Header()
        yield Static("Solar input", id="title")
        yield Label("DC kW (placeholder):")
        yield Input(value="100", id="dc-kw")
        yield Label("Inverter kW:")
        yield Input(value="80", id="inv-kw")

        # ---- Profile source ----------------------------------------------
        azs = list_helioscope_azimuths()
        user_files = list_user_solar_profiles()
        az_summary = (
            "azimuths available: " + ", ".join(str(a) for a in azs[:8])
            + (" …" if len(azs) > 8 else "")
            if azs else "no solar_base_data/ folders found"
        )
        yield Static(
            "Solar profile source — set ONE of the following.\n"
            "Leave both blank to use the synthetic half-sine fallback.\n",
            id="prof-help",
        )

        yield Label(
            f"Azimuth (degrees, 0 = North, 90 = East). "
            f"Default 0. {az_summary}"
        )
        yield Input(value="0", id="azimuth")

        files_summary = (
            "files in inputs/solar_profiles/: " + ", ".join(f.name for f in user_files[:5])
            + (" …" if len(user_files) > 5 else "")
            if user_files else "(no files present)"
        )
        yield Label(
            "Or specific Helioscope CSV path (takes priority over azimuth). "
            f"{files_summary}"
        )
        yield Input(
            value="",
            id="profile-path",
            placeholder="inputs/solar_profiles/<file>.csv",
        )

        yield Label("Base kWp the supplied CSV represents (default 100):")
        yield Input(value="100", id="profile-base-kwp")
        yield Footer()
