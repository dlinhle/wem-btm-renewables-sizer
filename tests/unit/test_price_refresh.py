"""Step 2 acceptance — §10A.6."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from wem_solar_bess_optimiser.cost_stack import network as net
from wem_solar_bess_optimiser.data import price_refresh

FY_DIR = (
    Path(price_refresh.__file__).parent / "price_lists" / "2026-27"
)
EXPECTED = json.loads(
    (Path(__file__).parent.parent / "fixtures" / "expected_prices_2026_27.json").read_text()
)


def test_vendored_files_present():
    assert (FY_DIR / "unbundled-pricing-tables-2026-27.xlsx").exists()
    assert (FY_DIR / "tables.json").exists()
    assert (FY_DIR / "tariff_to_table_mapping.json").exists()
    assert (FY_DIR / "checksums.json").exists()


def test_checksum_pinned():
    sums = json.loads((FY_DIR / "checksums.json").read_text())
    val = sums["unbundled-pricing-tables-2026-27.xlsx"]
    assert len(val) == 64 and all(c in "0123456789abcdef" for c in val)


@pytest.mark.parametrize("tariff", ["RT4", "RT17", "RT19"])
def test_reconciliation_against_pdf(tariff):
    """§10A.4: representative tariffs match the published 2026/27 PDF."""
    r = net.get_tariff_rates(tariff)
    expected = EXPECTED[tariff]
    for field, value in expected.items():
        got = getattr(r, field)
        assert got == pytest.approx(value, abs=1e-4), (
            f"{tariff}.{field}: expected {value}, got {got}"
        )


def test_context_manager_fy_switch():
    """use_price_list_fy redirects subsequent reads (§10A.3).

    The default FY is now 2026-27, but the prior-year list stays reachable via
    the context manager (fy_end=2026 -> the still-vendored 2025-26 directory),
    so RT4 resolves to its 2025-26 fixed charge inside the block.
    """
    with net.use_price_list_fy(2026):
        assert net.current_fy_label() == "2025-26"
        r = net.get_tariff_rates("RT4")
        assert r.fixed_c_per_day == pytest.approx(411.729, abs=1e-4)
    # back to default (active FY)
    assert net.current_fy_label() == "2026-27"


def test_active_fy_string_exposed():
    """§10A.6: active FY string is available for exports."""
    from wem_solar_bess_optimiser import ACTIVE_FY_PRICE_LIST

    assert ACTIVE_FY_PRICE_LIST == "2026-27"


def test_fallback_escalation():
    """§5.1: missing FY falls back to last + escalation."""
    r = net.get_tariff_rates("RT5")
    r10 = net.fallback_escalate_rates(r, years_beyond=10, esc_pct=2.5)
    if r.fixed_c_per_day is not None:
        assert r10.fixed_c_per_day == pytest.approx(r.fixed_c_per_day * 1.025**10, rel=1e-6)
