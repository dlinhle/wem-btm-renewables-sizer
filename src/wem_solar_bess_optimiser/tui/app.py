"""Main optimiser Textual app. SPEC §8."""
from __future__ import annotations

from textual.app import App

from .screens.bess import BESSScreen
from .screens.cost_stack import CostStackScreen
from .screens.home import HomeScreen
from .screens.load_input import LoadInputScreen
from .screens.optimiser import OptimiserScreen
from .screens.results import ResultsScreen
from .screens.site import SiteScreen
from .screens.solar import SolarScreen


class OptimiserApp(App):
    TITLE = "wem-optimiser"
    SCREENS = {
        "home": HomeScreen,
        "load": LoadInputScreen,
        "site": SiteScreen,
        "solar": SolarScreen,
        "cost": CostStackScreen,
        "bess": BESSScreen,
        "opt": OptimiserScreen,
        "results": ResultsScreen,
    }

    def __init__(self) -> None:
        super().__init__()
        # Lightweight in-memory project state passed between screens.
        self.project_state: dict = {}

    def on_mount(self) -> None:
        self.push_screen("home")


def main() -> int:
    OptimiserApp().run()
    return 0
