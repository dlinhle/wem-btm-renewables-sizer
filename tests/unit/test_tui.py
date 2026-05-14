"""Step 13 acceptance — §8.4. Smoke tests for the Textual app boot."""
from __future__ import annotations

import pytest


def test_app_constructs_without_error():
    from wem_solar_bess_optimiser.tui.app import OptimiserApp
    app = OptimiserApp()
    assert "home" in app.SCREENS
    assert "results" in app.SCREENS


def test_all_screens_importable():
    """SPEC §8.1: all 8 screens are present."""
    from wem_solar_bess_optimiser.tui.app import OptimiserApp
    expected = {"home", "load", "site", "solar", "cost", "bess", "opt", "results"}
    assert expected <= set(OptimiserApp.SCREENS.keys())


@pytest.mark.asyncio
async def test_app_pilot_navigates():
    from wem_solar_bess_optimiser.tui.app import OptimiserApp
    app = OptimiserApp()
    async with app.run_test() as pilot:
        # Initial screen is Home
        await pilot.pause()
        assert app.screen.__class__.__name__ == "HomeScreen"
        # Press "l" → load screen
        await pilot.press("l")
        await pilot.pause()
        assert app.screen.__class__.__name__ == "LoadInputScreen"
        # Escape back
        await pilot.press("escape")
        await pilot.pause()
