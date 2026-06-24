"""Unit tests for ``scripts/select_tariff.py``.

The script lives in ``scripts/`` (not an importable package), so it's loaded by
path. The Textual UI is exercised indirectly via the pure helpers the screen
calls (``run_selection`` / ``build_candidate_rows`` / ``format_summary``), plus a
construction smoke of the app — mirroring ``test_cost_stack_tui.py``. Crucially,
both ingestion paths are covered: a timeseries **CSV** and a full-year **NEM12**.
"""
from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

import pandas as pd
import pytest

ROOT = Path(__file__).parent.parent.parent
SCRIPT = ROOT / "scripts" / "select_tariff.py"
FIXTURES = ROOT / "tests" / "fixtures"
CSV_FIXTURE = FIXTURES / "factory_500mwh_load.csv"


def _load_module(path: Path, name: str):
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # Register before exec so @dataclass can resolve the module during class build.
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


st = _load_module(SCRIPT, "select_tariff_script")
_mknem = _load_module(FIXTURES / "make_nem12_sample.py", "make_nem12_sample")


def test_parse_cli_defaults():
    inp, print_only = st._parse_cli([])
    assert inp.load == ""
    assert inp.voltage == "LV"
    assert inp.power_factor == "0.9"
    assert inp.tni == "WMUR"
    assert inp.include_rt5_rt6 is True
    assert inp.exclude_demand_tariffs is False
    assert print_only is False


def test_parse_cli_overrides():
    inp, print_only = st._parse_cli(
        ["x.csv", "--voltage", "HV", "--pf", "0.95", "--no-rt5-rt6",
         "--energy-only", "--print", "--nmi", "NMI1", "--fy-end", "2026"]
    )
    assert inp.load == "x.csv"
    assert inp.voltage == "HV"
    assert inp.power_factor == "0.95"
    assert inp.nmi == "NMI1"
    assert inp.fy_end == "2026"
    assert inp.include_rt5_rt6 is False
    assert inp.exclude_demand_tariffs is True
    assert print_only is True


def test_run_selection_csv():
    """Timeseries CSV is ingested and a cheapest tariff is chosen."""
    series, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE)))
    assert series.attrs["source_type"] == "CSV"
    assert result.chosen
    rows = st.build_candidate_rows(result)
    # First row is the cheapest, tagged, and matches result.chosen.
    assert rows[0][0] == result.chosen
    assert rows[0][3] == "<- cheapest"
    cost = st._chosen_cost(result)
    assert cost is not None and cost > 0
    # Priced rows are sorted cheapest -> dearest.
    priced = [c for c in result.candidates if c.annual_aud is not None]
    assert st._chosen_cost(result) == min(c.annual_aud for c in priced)
    # Loose regression guard against unintended selection drift. Coupled to the
    # vendored price list, so the band is deliberately wide.
    assert result.chosen == "RT6"
    assert 40_000 < cost < 70_000


def test_run_selection_nem12(tmp_path):
    """A full-year NEM12 file is content-sniffed and accepted (source NEM12)."""
    nem = tmp_path / "year.dat"
    _mknem.make_nem12(nem, n_days=366)
    series, result = st.run_selection(st._Inputs(load=str(nem)))
    assert series.attrs["source_type"] == "NEM12"
    assert series.attrs["nmi"]
    assert result.chosen


def test_nem12_with_csv_extension_is_sniffed(tmp_path):
    """NEM12 content with a .csv extension still routes to the NEM12 parser."""
    nem = tmp_path / "looks_like.csv"
    _mknem.make_nem12(nem, n_days=366)
    series, _result = st.run_selection(st._Inputs(load=str(nem)))
    assert series.attrs["source_type"] == "NEM12"


def test_energy_only_excludes_demand_tariffs():
    _series, result = st.run_selection(
        st._Inputs(load=str(CSV_FIXTURE), exclude_demand_tariffs=True)
    )
    excluded = [c for c in result.candidates
                if c.annual_aud is None and "demand-billed" in c.reason]
    assert excluded  # at least one demand-billed tariff was filtered out
    chosen = next(c for c in result.candidates if c.code == result.chosen)
    assert chosen.annual_aud is not None  # winner is a real, priced tariff


def test_bad_inputs_raise():
    with pytest.raises(ValueError):
        st.run_selection(st._Inputs(load=""))
    with pytest.raises(ValueError):
        st.run_selection(st._Inputs(load=str(CSV_FIXTURE), power_factor="abc"))
    with pytest.raises(ValueError):
        st.run_selection(st._Inputs(load=str(CSV_FIXTURE), voltage="XX"))


def test_format_summary_lines():
    series, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE)))
    headline, detail = st.format_summary(series, result)
    assert "Cheapest eligible tariff" in headline
    assert "MWh/yr" in detail and "source CSV" in detail


def test_build_app_smoke():
    """Construct the Textual app so the import graph is exercised; don't run()."""
    app = st._build_app(st._Inputs(load="foo.csv"))
    assert app.TITLE == "wem-select-tariff"


# --------------------------------------------------------------------------- #
# Helper-branch coverage
# --------------------------------------------------------------------------- #


def test_build_candidate_rows_includes_ineligible():
    """Ineligible tariffs appear with 'no', the em-dash placeholder, and a reason."""
    _series, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE)))
    rows = st.build_candidate_rows(result)
    ineligible = [r for r in rows if r[1] == "no"]
    assert ineligible  # residential / out-of-band tariffs are present
    assert all(r[2] == "—" for r in ineligible)
    assert any("residential" in r[3] for r in ineligible)


def test_multi_nmi_note():
    """Note fires only for a multi-NMI file with no explicit NMI chosen."""
    s = pd.Series([1.0, 2.0])
    s.attrs.update(available_nmis=["A", "B"], nmi="A")
    assert "NMIs" in st.multi_nmi_note(s, "")      # several NMIs, none picked
    assert st.multi_nmi_note(s, "A") == ""          # explicit NMI -> silent
    s.attrs["available_nmis"] = ["A"]
    assert st.multi_nmi_note(s, "") == ""           # single NMI -> silent


def test_fy_override_respected():
    """An explicit FY end is echoed on the result, independent of the data's FY."""
    _s, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE), fy_end="2025"))
    assert result.fy_end == 2025  # auto would be 2026 for this fixture


def test_hv_filters_lv_tariffs():
    """An HV site disqualifies LV-only tariffs with a voltage reason."""
    _s, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE), voltage="HV"))
    rt2 = next(c for c in result.candidates if c.code == "RT2")
    assert not rt2.eligible
    assert "voltage" in rt2.reason.lower()


def test_pf_out_of_range_rejected():
    """Power factor must be in (0, 1]; >1 is unphysical and rejected."""
    with pytest.raises(ValueError):
        st.run_selection(st._Inputs(load=str(CSV_FIXTURE), power_factor="1.5"))


def test_no_priced_fallback_is_flagged():
    """P0 regression: when nothing prices out, the bare fallback code must NOT be
    presented as the cheapest *eligible* tariff."""
    series, result = st.run_selection(
        st._Inputs(load=str(CSV_FIXTURE), voltage="HV", include_rt5_rt6=False)
    )
    # HV: all LV tariffs fail voltage; RT5/RT6 excluded; RT7/RT8 need a TNI.
    assert st._chosen_cost(result) is None
    headline, _detail = st.format_summary(series, result)
    assert "Cheapest eligible tariff" not in headline
    assert "No eligible priced tariff" in headline


# --------------------------------------------------------------------------- #
# Entry-point / --print integration
# --------------------------------------------------------------------------- #


def test_main_print_success(capsys):
    rc = st.main(["--print", str(CSV_FIXTURE)])
    assert rc == 0
    out = capsys.readouterr().out
    assert "Cheapest eligible tariff" in out
    assert "RT6" in out
    assert "Annual $ (AUD)" in out


def test_main_print_missing_file(capsys):
    rc = st.main(["--print", str(FIXTURES / "does_not_exist.csv")])
    assert rc == 1
    assert "Error" in capsys.readouterr().err


def test_print_report_table(capsys):
    series, result = st.run_selection(st._Inputs(load=str(CSV_FIXTURE)))
    st._print_report(series, result)
    out = capsys.readouterr().out
    assert "Tariff" in out and "Annual $ (AUD)" in out
    assert "<- cheapest" in out


# --------------------------------------------------------------------------- #
# Textual form: drive the real compute chain headlessly
# --------------------------------------------------------------------------- #


@pytest.mark.asyncio
async def test_tui_compute_pilot():
    """Press Ctrl-R on the real form and assert the table + status populate.

    Covers the screen wiring (_read_inputs -> run_selection -> _populate_table ->
    _set_status) that the pure-helper tests don't reach.
    """
    from textual.widgets import DataTable, Static

    app = st._build_app(st._Inputs(load=str(CSV_FIXTURE)))
    async with app.run_test() as pilot:
        await pilot.press("ctrl+r")
        await pilot.pause()
        screen = app.screen
        table = screen.query_one("#candidates", DataTable)
        assert table.row_count > 0
        first = [str(table.get_cell_at((0, col))) for col in range(4)]
        assert first[0]  # a tariff code
        assert first[3] == "<- cheapest"
        status = str(screen.query_one("#status", Static).render())
        assert "Cheapest eligible tariff" in status
