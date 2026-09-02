"""BESS state model — SoC, RTE, coupling. SPEC §6.1, §6.2."""
from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pandas as pd

from ..domain.types import BESSConfig

INVERTER_EFF = 0.98


@dataclass
class DispatchResult:
    charge_kwh: pd.Series   # AC, kWh per interval
    discharge_kwh: pd.Series  # AC, kWh per interval
    soc_kwh: pd.Series        # state of charge (end of interval)
    grid_import_kwh: pd.Series
    grid_export_kwh: pd.Series
    # Renewable energy thrown away rather than exported -- the battery was full
    # (or unavailable) and the export cap was binding. Distinct from
    # ``grid_export_kwh``: both are unusable to the site, but only curtailment
    # never leaves the inverter. Optional so existing constructions still work;
    # ``curtailed_or_zero`` gives a safe series either way.
    curtailed_kwh: pd.Series | None = None

    @property
    def curtailed_or_zero(self) -> pd.Series:
        if self.curtailed_kwh is None:
            return pd.Series(0.0, index=self.charge_kwh.index, name="curtailed_kwh")
        return self.curtailed_kwh


def soc_bounds(cfg: BESSConfig) -> tuple[float, float]:
    return cfg.soc_min * cfg.energy_kwh, cfg.soc_max * cfg.energy_kwh


def step_soc(
    soc: float,
    charge: float,
    discharge: float,
    cfg: BESSConfig,
) -> float:
    """Advance SoC by one interval using one-way efficiency η = sqrt(RTE).

    charge / discharge are AC-side kWh (grid-facing).
    """
    eta = cfg.rte_one_way
    soc_min_kwh, soc_max_kwh = soc_bounds(cfg)
    new = soc + eta * charge - (1.0 / eta) * discharge
    return float(np.clip(new, soc_min_kwh, soc_max_kwh))


def apply_coupling_topology(
    solar_ac: pd.Series,
    bess_charge: pd.Series,
    bess_discharge: pd.Series,
    load: pd.Series,
    cfg: BESSConfig,
    inverter_kw_solar: float | None = None,
) -> tuple[pd.Series, pd.Series]:
    """Net meter result given AC or DC coupling. SPEC §6.2.

    Returns (grid_import_kwh, grid_export_kwh) per 30-min interval (≥0).
    """
    interval_h = 0.5
    if cfg.coupling == "AC":
        net = load + bess_charge - solar_ac - bess_discharge
    else:
        # DC-coupled: solar + bess discharge share the inverter rating; we model
        # the extra-tight clipping bound here. Charge from solar bypasses one
        # conversion (no extra penalty applied to charge). Grid-charging is
        # disallowed under DC coupling unless allow_grid_charge is set, in which
        # case the η is squared (handled in dispatch_rule).
        if inverter_kw_solar is None:
            inverter_kw_solar = cfg.power_kw
        ac_out = (solar_ac + bess_discharge).clip(upper=inverter_kw_solar * interval_h)
        net = load + bess_charge - ac_out
    grid_import = net.clip(lower=0.0)
    grid_export_raw = (-net).clip(lower=0.0)
    if not cfg.export_allowed:
        grid_export = pd.Series(0.0, index=grid_export_raw.index)
    elif cfg.export_cap_kw is not None:
        grid_export = grid_export_raw.clip(upper=cfg.export_cap_kw * interval_h)
    else:
        grid_export = grid_export_raw
    return grid_import.rename("grid_import_kwh"), grid_export.rename("grid_export_kwh")
