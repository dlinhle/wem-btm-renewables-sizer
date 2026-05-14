"""Unit tests for the standalone cost-stack TUI helpers.

The Textual UI itself is exercised indirectly — we test the pure functions that
build the table rows and the methodology block, plus a smoke run of the
underlying calculator the screen invokes.
"""
from __future__ import annotations

from pathlib import Path

import pandas as pd

from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import SiteStandingData
from wem_solar_bess_optimiser.io.timeseries import (
    check_coverage,
    load_csv,
    select_most_recent_12_months,
)
from wem_solar_bess_optimiser.tui_cost_stack.app import (
    _parse_cli,
    build_component_rows,
    format_methodology,
)

ROOT = Path(__file__).parent.parent.parent
FIXTURE = ROOT / "tests" / "fixtures" / "factory_500mwh_load.csv"
TEMPLATE = (
    ROOT / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"
)


def test_parse_cli_defaults():
    inp = _parse_cli([])
    assert inp.load_csv == ""
    assert inp.tariff == "RT36"
    assert inp.tni == "WMUR"
    assert inp.voltage == "LV"
    assert inp.power_factor == "0.95"


def test_parse_cli_overrides():
    inp = _parse_cli(["my.csv", "--tariff", "RT4", "--tni", "EPP", "--voltage", "HV", "--pf", "0.90"])
    assert inp.load_csv == "my.csv"
    assert inp.tariff == "RT4"
    assert inp.tni == "EPP"
    assert inp.voltage == "HV"
    assert inp.power_factor == "0.90"


def test_build_component_rows_total_consistency():
    """Sum of per-component AUD must equal the TOTAL row exactly."""
    df = load_csv(FIXTURE)
    check_coverage(df)
    load = select_most_recent_12_months(df)["kWh"]
    cost_inputs = load_cost_stack(TEMPLATE)
    site = SiteStandingData(tni="WMUR", current_tariff="RT5")
    res = compute_cost_stack(load, site, cost_inputs, tariff="RT5")

    rows = build_component_rows(res, total_kwh=float(load.sum()))
    # Last row is TOTAL.
    assert rows[-1][0] == "TOTAL"
    # Sum of dollar amounts on non-total rows ≈ total.
    component_sum = sum(r[1] for r in rows[:-1])
    assert abs(component_sum - rows[-1][1]) < 1.0  # AUD rounding

    # Avg $/kWh on TOTAL = total / kWh.
    total_kwh = float(load.sum())
    assert rows[-1][2] == res.total_aud / total_kwh
    # Reasonable: a few cents to ~$1 per kWh for a SWIS C&I customer.
    assert 0.05 < rows[-1][2] < 1.0

    # All components have a defined $/kWh and % share.
    for name, _amt, per_kwh, pct in rows:
        assert per_kwh == per_kwh  # not NaN
        assert pct == pct
        assert isinstance(name, str) and name


def test_build_component_rows_handles_zero_kwh():
    """Guard against divide-by-zero when load is empty."""
    class _Stub:
        total_aud = 0.0
        energy_aud = network_aud = ircr_aud = ess_aud = 0.0
        market_fees_aud = lgc_aud = stc_aud = 0.0
        renewable_product_aud = losses_uplift_aud = export_revenue_aud = 0.0
        methodology = {}

    rows = build_component_rows(_Stub(), total_kwh=0.0)
    # Doesn't blow up; everything is 0.
    assert rows[-1] == ("TOTAL", 0.0, 0.0, 100.0)


def test_format_methodology_renders_ircr_and_network():
    df = load_csv(FIXTURE)
    check_coverage(df)
    load = select_most_recent_12_months(df)["kWh"]
    cost_inputs = load_cost_stack(TEMPLATE)
    site = SiteStandingData(tni="WMUR", current_tariff="RT5")
    res = compute_cost_stack(load, site, cost_inputs, tariff="RT5")

    text = format_methodology(res)
    assert "IRCR mode" in text
    assert "Network per FY" in text
    # Mentions the FY end year that the load profile spans.
    fy_end = res.methodology["network_per_fy"][0]["fy_end"]
    assert f"FY{fy_end}" in text


def test_tui_app_can_be_instantiated_without_running():
    """Construct the App so the import graph is exercised; don't call run()."""
    from wem_solar_bess_optimiser.tui_cost_stack.app import (
        CostStackApp,
        CostStackScreen,
        _Inputs,
    )

    app = CostStackApp(_Inputs(load_csv="foo.csv"))
    assert app.TITLE == "wem-cost-stack"
    # Screen can be built with the same inputs.
    screen = CostStackScreen(_Inputs())
    assert screen is not None
