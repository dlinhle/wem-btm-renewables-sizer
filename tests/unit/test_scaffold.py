"""Step 1 acceptance: package imports, console scripts exist, tests run."""
from __future__ import annotations


def test_package_imports():
    import wem_solar_bess_optimiser as pkg

    assert pkg.__version__
    assert pkg.ACTIVE_FY_PRICE_LIST == "2025-26"


def test_main_optimiser_entry_point_importable():
    from wem_solar_bess_optimiser.tui.app import OptimiserApp, main

    assert callable(main)
    assert OptimiserApp.__name__ == "OptimiserApp"


def test_yaml_editor_entry_point_importable():
    from wem_solar_bess_optimiser.tui_yaml.app import YamlEditorApp, main

    assert callable(main)
    assert YamlEditorApp.__name__ == "YamlEditorApp"
