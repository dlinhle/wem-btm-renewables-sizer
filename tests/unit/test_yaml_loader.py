"""Step 5 acceptance — §5A.7."""
from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack
from wem_solar_bess_optimiser.domain.types import (
    BESSConfig,
    CostStackInputs,
    FinanceConfig,
    OptimiserConfig,
    SiteStandingData,
    SolarConfig,
)
from wem_solar_bess_optimiser.utils.intervals import (
    cap_year_end_for,
    cy_for,
    fy_end_for,
    resolve_rate,
)

TEMPLATE = Path(__file__).parent.parent.parent / "src" / "wem_solar_bess_optimiser" / "data" / "cost_stack_template.yaml"


def test_template_loads():
    inp = load_cost_stack(
        TEMPLATE,
        project_start=pd.Timestamp("2025-07-01"),
        project_life_years=25,
    )
    assert isinstance(inp, CostStackInputs)
    assert inp.energy_pricing.mode == "tou_peak_offpeak"
    assert inp.stc.phaseout_year == 2031


def test_resolution_at_known_year():
    inp = load_cost_stack(TEMPLATE)
    # ESS FY26 = 1.50
    assert resolve_rate(inp.ess.rate_per_mwh_fy, 2026) == pytest.approx(1.50, abs=1e-9)


def test_resolution_with_escalation_beyond_horizon():
    inp = load_cost_stack(TEMPLATE)
    # ESS series ends at FY28=1.60, escalation 2.5% → FY29 = 1.60 * 1.025
    expected = 1.60 * (1.025 ** 1)
    got = resolve_rate(inp.ess.rate_per_mwh_fy, 2029)
    assert got == pytest.approx(expected, rel=1e-9)
    # FY51 (25 years beyond FY26 start)
    expected_long = 1.60 * (1.025 ** (2051 - 2028))
    got_long = resolve_rate(inp.ess.rate_per_mwh_fy, 2051)
    assert got_long == pytest.approx(expected_long, rel=1e-9)


def test_long_horizon_no_error():
    load_cost_stack(
        TEMPLATE,
        project_start=pd.Timestamp("2025-07-01"),
        project_life_years=25,
    )


def test_missing_series_raises():
    import yaml
    raw = yaml.safe_load(TEMPLATE.read_text(encoding="utf-8"))
    del raw["ess"]
    import tempfile
    with tempfile.NamedTemporaryFile("w", suffix=".yaml", delete=False, encoding="utf-8") as f:
        yaml.safe_dump(raw, f)
        bad = f.name
    with pytest.raises(KeyError):
        load_cost_stack(bad)


def test_calendar_pivots():
    assert cy_for(pd.Timestamp("2025-12-31 23:30")) == 2025
    assert cy_for(pd.Timestamp("2026-01-01 00:00")) == 2026
    assert cap_year_end_for(pd.Timestamp("2025-09-30 23:30")) == 2025
    assert cap_year_end_for(pd.Timestamp("2025-10-01 00:00")) == 2026
    assert fy_end_for(pd.Timestamp("2025-06-30 23:30")) == 2025
    assert fy_end_for(pd.Timestamp("2025-07-01 00:00")) == 2026


def test_defaults_instantiate_with_round_trip():
    """SPEC §2: all models instantiate with defaults; JSON round-trip preserves values."""
    site = SiteStandingData(tni="WMUR")
    solar = SolarConfig(dc_kw=100.0, inverter_kw=80.0)
    bess = BESSConfig(power_kw=50.0, energy_kwh=100.0)
    finance = FinanceConfig()
    optimiser = OptimiserConfig()
    for m in (site, solar, bess, finance, optimiser):
        round_trip = type(m).model_validate_json(m.model_dump_json())
        assert round_trip.model_dump() == m.model_dump()
