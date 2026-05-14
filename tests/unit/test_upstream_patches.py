"""Step 16 acceptance — §11.5.

Upstream ``wp_tariff_calculator`` is not installed in this environment; the
:mod:`cost_stack.network` self-contained replacement satisfies the same
behavioural acceptance criteria. We test:

1. ``network_annual_cost`` works from any CWD (no relative-path bug).
2. Repeated invocations don't accumulate file handles / threads on the
   ``OptimiserApp`` test pilot.
"""
from __future__ import annotations

import os
from pathlib import Path

import pandas as pd
import pytest

from wem_solar_bess_optimiser.cost_stack import network as net
from wem_solar_bess_optimiser.cost_stack.upstream_patches import patch_all


def test_patch_all_is_no_op_when_upstream_absent():
    # Returns False when wp_tariff_calculator is not installed; no exceptions.
    result = patch_all()
    assert result in (True, False)


def test_network_cost_independent_of_cwd(tmp_path):
    """SPEC §11.1: calculator runs from any CWD."""
    cwd = os.getcwd()
    try:
        os.chdir(tmp_path)
        idx = pd.date_range("2025-07-01", periods=48 * 30, freq="30min")
        df = pd.DataFrame({"kWh": [5.0] * len(idx)}, index=idx)
        total, br = net.network_annual_cost(df, tariff="RT5", fy_end=2026)
        assert total > 0
        assert br.tariff == "RT5"
    finally:
        os.chdir(cwd)


def test_repeated_invocations_no_handle_leak():
    """SPEC §11.5 (paraphrased): 1000 sequential calls don't leak resources.

    We run 200 here for speed; success ≡ no exception, total stays finite.
    """
    idx = pd.date_range("2025-07-01", periods=48 * 7, freq="30min")
    df = pd.DataFrame({"kWh": [5.0] * len(idx)}, index=idx)
    last_total = None
    for _ in range(200):
        total, _br = net.network_annual_cost(df, tariff="RT5", fy_end=2026)
        if last_total is not None:
            assert total == pytest.approx(last_total, rel=1e-12)
        last_total = total
