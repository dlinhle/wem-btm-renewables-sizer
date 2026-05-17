"""Equivalence test: the Numba-JIT kernel must produce identical results
to the pure-Python fallback for the dispatch_rule loop.

Numba exposes ``.py_func`` on every ``@njit``-decorated function — that's
the original Python source. We use it to drive both paths in one process
without needing to install/uninstall Numba between runs.
"""
from __future__ import annotations

import numpy as np
import pandas as pd
import pytest

from wem_solar_bess_optimiser.bess import dispatch_rule as _dr_mod
from wem_solar_bess_optimiser.bess.dispatch_rule import (
    _HAS_NUMBA,
    _dispatch_rule_kernel,
    dispatch_rule,
)
from wem_solar_bess_optimiser.domain.types import BESSConfig


@pytest.mark.skipif(not _HAS_NUMBA, reason="numba not installed — no JIT path to compare against")
def test_kernel_jit_matches_pure_python_on_canonical_scenario():
    """Drive ``dispatch_rule`` once with the JIT kernel, once with the
    raw Python source (``.py_func``), and assert charge / discharge /
    SoC arrays are numerically identical.
    """
    # Hot Season weekday with morning-spike pricing so all three
    # branches (surplus, in-window, out-of-window expensive) get exercised.
    idx = pd.date_range("2026-01-05", periods=48 * 3, freq="30min")
    load = pd.Series(10.0, index=idx, dtype=float)
    solar = pd.Series(0.0, index=idx, dtype=float)
    solar.iloc[20:28] = 14.0  # midday surplus on day 1
    price = pd.Series(0.05, index=idx, dtype=float)
    price.iloc[18:24] = 5.0   # morning spike day 1
    cfg = BESSConfig(
        power_kw=20.0, energy_kwh=50.0, rte_one_way=0.92,
        initial_soc=0.5, allow_grid_charge=True,
    )

    # Path A: JIT kernel (whatever Numba compiled).
    res_jit = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)

    # Path B: raw Python source. Swap the kernel attribute on the
    # module, call dispatch_rule, restore.
    py_kernel = _dispatch_rule_kernel.py_func
    original = _dr_mod._dispatch_rule_kernel
    try:
        _dr_mod._dispatch_rule_kernel = py_kernel
        res_py = dispatch_rule(load, solar, cfg, marginal_price_per_kwh=price)
    finally:
        _dr_mod._dispatch_rule_kernel = original

    np.testing.assert_allclose(
        res_jit.charge_kwh.to_numpy(), res_py.charge_kwh.to_numpy(),
        atol=1e-12, rtol=1e-12,
    )
    np.testing.assert_allclose(
        res_jit.discharge_kwh.to_numpy(), res_py.discharge_kwh.to_numpy(),
        atol=1e-12, rtol=1e-12,
    )
    np.testing.assert_allclose(
        res_jit.soc_kwh.to_numpy(), res_py.soc_kwh.to_numpy(),
        atol=1e-12, rtol=1e-12,
    )


def test_kernel_returns_three_arrays_matching_input_length():
    """Sanity check on the kernel signature regardless of JIT status."""
    n = 96
    load = np.full(n, 5.0)
    solar = np.zeros(n)
    mp = np.full(n, 0.1)
    in_window = np.zeros(n, dtype=np.bool_)
    rem = np.zeros(n, dtype=np.int64)
    c, d, soc = _dispatch_rule_kernel(
        load, solar, mp, in_window, rem,
        p_kwh=5.0, eta=0.9, inv_eta=1.0 / 0.9,
        soc_min_kwh=5.0, soc_max_kwh=45.0, soc_init=25.0,
        expensive_threshold=1.0, cheap_threshold=0.01,
        allow_grid_charge=False,
    )
    assert c.shape == (n,)
    assert d.shape == (n,)
    assert soc.shape == (n,)
    # SoC must remain inside the bounds.
    assert (soc >= 5.0 - 1e-9).all()
    assert (soc <= 45.0 + 1e-9).all()
