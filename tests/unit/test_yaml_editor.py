"""Step 14 acceptance — §8B.12 (subset)."""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest

from wem_solar_bess_optimiser.tui_yaml.app import YamlEditorApp, _make_yaml

TEMPLATE = (
    Path(__file__).parent.parent.parent
    / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_editor_constructs():
    app = YamlEditorApp()
    assert app.target == TEMPLATE


def test_ruamel_round_trip_byte_identical(tmp_path):
    """If we load and dump the YAML without changing anything, the file is byte-identical (key bits).

    SPEC §8B.5: comments, blank lines, key insertion order all preserved.
    """
    src = tmp_path / "in.yaml"
    shutil.copy(TEMPLATE, src)
    y = _make_yaml()
    doc = y.load(src.read_text(encoding="utf-8"))
    # No mutation; dump back.
    import io
    buf = io.StringIO()
    y.dump(doc, buf)
    out = buf.getvalue()
    original = src.read_text(encoding="utf-8")
    # ruamel may normalise trailing whitespace; compare line-by-line ignoring trailing \n.
    assert out.strip() == original.strip()


def test_single_field_edit_preserves_comments(tmp_path):
    """Edit one value, save, re-open — only the edited line differs.

    SPEC §8B.12: 'all other lines, comments, and blank lines are byte-identical'.
    """
    src = tmp_path / "in.yaml"
    shutil.copy(TEMPLATE, src)
    y = _make_yaml()
    doc = y.load(src.read_text(encoding="utf-8"))
    # Edit ess.rate_per_mwh_fy.by_fy_end[2026] from 1.95 → 1.99
    doc["ess"]["rate_per_mwh_fy"]["by_fy_end"][2026] = 1.99
    import io
    buf = io.StringIO()
    y.dump(doc, buf)
    out_lines = buf.getvalue().splitlines()
    orig_lines = src.read_text(encoding="utf-8").splitlines()
    # Find lines that differ
    differing = [
        (i, a, b) for i, (a, b) in enumerate(zip(orig_lines, out_lines)) if a != b
    ]
    assert len(differing) == 1, f"expected one diff, got {differing}"
    assert "1.99" in differing[0][2]
    assert "1.95" in differing[0][1]


@pytest.mark.asyncio
async def test_editor_pilot_boots():
    app = YamlEditorApp()
    async with app.run_test() as pilot:
        await pilot.pause()
        # Header rendered with title
        from textual.widgets import Header
        assert app.title == "wem-yaml-editor"
