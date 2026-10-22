"""Perfect-foresight LP dispatch with linopy + HiGHS. SPEC §6.4."""
from __future__ import annotations

import numpy as np
import pandas as pd

from ..domain.types import BESSConfig
from .model import DispatchResult


def dispatch_lp(
    load_kwh: pd.Series,
    solar_ac_kwh: pd.Series,
    cfg: BESSConfig,
    marginal_price_per_kwh: pd.Series,
    export_price_per_kwh: pd.Series | None = None,
    ircr_price_per_kwh: float = 0.0,
    ircr_eligible: "np.ndarray | None" = None,
    ircr_top_k: int = 12,
    demand_groups: "np.ndarray | None" = None,
    demand_cost_per_kwh: "np.ndarray | None" = None,
) -> DispatchResult:
    """Solve a single-year LP for BESS dispatch.

    Decision variables (per interval): c (charge AC), d (discharge AC), g (grid import),
    x (grid export), s (SoC). Constraints per SPEC §6.4.

    IRCR peak-shave incentive (``ircr_*`` args): the real IRCR charge is driven
    by the *median of the top-K* grid-import intervals inside the Hot-Season
    weekday peak window — a capacity charge the energy-only objective is blind
    to. ``ircr_eligible`` is a bool mask over the load index marking those
    eligible intervals; ``ircr_price_per_kwh`` is the marginal capacity value
    ($/kWh) applied to the sum of the top-``ircr_top_k`` eligible imports. Left
    at the defaults (price 0), the LP behaves exactly as before.

    Network demand charge (``demand_*`` args): a tariff that bills the maximum
    import in a period (a month's on-peak half-hours for RT36, the year for
    RT6) is represented exactly by one variable per period that bounds every
    import in it from above. ``demand_groups`` maps each interval to its
    period (``-1`` = not billed); ``demand_cost_per_kwh[k]`` is the dollar cost
    of one more kWh-per-half-hour on period ``k``'s maximum (the c/kVA/day
    rate x days x 2 / power factor / 100). Left as ``None``, nothing changes.
    """
    import linopy

    idx = load_kwh.index
    n = len(idx)
    interval_h = 0.5
    soc_min_kwh = cfg.soc_min * cfg.energy_kwh
    soc_max_kwh = cfg.soc_max * cfg.energy_kwh
    initial = max(soc_min_kwh, min(soc_max_kwh, cfg.initial_soc * cfg.energy_kwh))
    eta = cfg.rte_one_way
    p_kwh = cfg.power_kw * interval_h
    # Physical upper bounds prevent the LP exploiting price = 0 (zero-load)
    # intervals as a free-energy loophole. Per the balance constraint
    # g = c + x + curt - d + load - solar; the binding cap is
    # max(load) + max(charge) + max(export). Multiply by a small slack so the
    # LP has room around saw-tooth corners.
    load_max_per_interval = float(load_kwh.max()) if len(load_kwh) else 0.0
    solar_max_per_interval = float(solar_ac_kwh.max()) if len(solar_ac_kwh) else 0.0
    if cfg.export_allowed and cfg.export_cap_kw is not None:
        export_cap = cfg.export_cap_kw * interval_h
    elif cfg.export_allowed:
        # Default: cap at the maximum physical injection the site can produce
        # via its inverter + battery, with a 50 % slack.
        export_cap = max(p_kwh + solar_max_per_interval, 1e-3) * 1.5
    else:
        export_cap = 0.0
    # Sites with existing behind-the-meter generation have net-export intervals
    # (negative net load). That injection was physically metered as grid export
    # and must be able to flow out, independent of the *new* system's export cap
    # — otherwise the energy balance is infeasible whenever the pre-existing
    # net injection exceeds what charging + the new export cap can absorb. Give
    # the export variable enough headroom to pass it through. Export is priced
    # at zero here (year1 passes no export price), so this cannot distort the
    # objective: the LP only exports when the balance forces it.
    net_load = load_kwh.to_numpy(copy=False) - solar_ac_kwh.to_numpy(copy=False)
    site_net_inject = float(-net_load.min()) if len(net_load) else 0.0
    if site_net_inject > 0.0:
        export_cap = max(export_cap, site_net_inject * 1.5)
    g_max = max(load_max_per_interval + p_kwh + export_cap, 1e-3) * 1.5

    m = linopy.Model()
    t_coords = pd.Index(range(n), name="t")
    c = m.add_variables(lower=0.0, upper=p_kwh, coords=[t_coords], name="c")
    d = m.add_variables(lower=0.0, upper=p_kwh, coords=[t_coords], name="d")
    g = m.add_variables(lower=0.0, upper=g_max, coords=[t_coords], name="g")
    x = m.add_variables(lower=0.0, upper=export_cap, coords=[t_coords], name="x")
    s = m.add_variables(lower=soc_min_kwh, upper=soc_max_kwh, coords=[t_coords], name="s")
    # Solar curtailment: lets the LP throw away energy when battery is full and
    # export is capped (otherwise infeasible). Free, no cost in objective.
    curt = m.add_variables(lower=0.0, coords=[t_coords], name="curt")

    # Energy balance: load + c + x + curt == solar + d + g
    load_arr = load_kwh.to_numpy(copy=False)
    solar_arr = solar_ac_kwh.to_numpy(copy=False)
    rhs_const = pd.Series(load_arr - solar_arr, index=t_coords)
    m.add_constraints(c + x + curt - d - g == -rhs_const, name="balance")
    # Curtailment can never exceed solar.
    m.add_constraints(curt - pd.Series(solar_arr, index=t_coords) <= 0, name="curt_cap")

    # SoC dynamics: s[0] = initial + eta*c[0] - (1/eta)*d[0]
    #               s[t] = s[t-1] + eta*c[t] - (1/eta)*d[t]   for t >= 1
    # Express the recurrence as: s[t] - s_prev - eta*c[t] + (1/eta)*d[t] == 0
    # where s_prev = initial for t=0 and s[t-1] otherwise. We use linopy's
    # roll() which wraps without NaNs; we then patch the t=0 element via a
    # separate constraint that overrides the wrap.
    s_prev_rolled = s.roll(t=1)  # s_prev_rolled[0] = s[n-1] (we'll override)
    soc_resid_t1n = s.isel(t=slice(1, n)) - s_prev_rolled.isel(t=slice(1, n)) \
        - eta * c.isel(t=slice(1, n)) + (1.0 / eta) * d.isel(t=slice(1, n))
    m.add_constraints(soc_resid_t1n == 0, name="soc_dyn")
    soc_resid_t0 = s.isel(t=0) - eta * c.isel(t=0) + (1.0 / eta) * d.isel(t=0)
    m.add_constraints(soc_resid_t0 == initial, name="soc_initial")

    # Grid-charge restriction. AC-coupled, the battery and the load share one
    # bus, so "from solar" means from the surplus over load: capping charge at
    # the solar output alone would let the battery take solar the load needed
    # while the grid served the load, which is grid charging by another name.
    # DC-coupled, the array charges the battery ahead of the inverter, so the
    # output itself is the cap.
    if not cfg.allow_grid_charge:
        cap = solar_arr if cfg.coupling == "DC" else np.maximum(solar_arr - load_arr, 0.0)
        m.add_constraints(c - pd.Series(cap, index=t_coords) <= 0, name="no_grid_charge")

    # Objective: minimise Σ (price × g) − Σ (export_price × x)
    price = marginal_price_per_kwh.reindex(idx, fill_value=0.0).to_numpy(copy=False)
    if export_price_per_kwh is None:
        export_price = np.zeros(n)
    else:
        export_price = export_price_per_kwh.reindex(idx, fill_value=0.0).to_numpy(copy=False)
    p_series = pd.Series(price, index=t_coords)
    e_series = pd.Series(export_price, index=t_coords)
    # Small tie-breaker (well below any real $/kWh) so the solver picks the
    # minimum-volume solution among equally-priced optima.
    tie_breaker = 1e-7
    obj = (p_series * g - e_series * x + tie_breaker * (g + x + c + d)).sum()

    # IRCR peak-shave incentive. The IRCR charge is set by the median of the
    # top-K in-window grid imports; we penalise the *sum of the top-K* eligible
    # imports as a convex, LP-representable surrogate:
    #   sum_of_topK(g) = min_tau ( K·tau + Σ_t max(g_t − tau, 0) )
    # priced at the marginal capacity value ircr_price_per_kwh. This gives the
    # LP a reason to discharge into those peaks — the dominant BESS value
    # driver — which the energy-only objective ignored. u_t is pinned to 0
    # outside the eligible window; tau (the K-th-largest threshold) and the
    # eligible u_t are the only extra variables.
    if (
        ircr_price_per_kwh > 0.0
        and ircr_eligible is not None
        and bool(np.asarray(ircr_eligible).any())
    ):
        elig = np.asarray(ircr_eligible, dtype=bool)
        elig_pos = np.where(elig)[0]
        k_eff = int(min(ircr_top_k, len(elig_pos)))
        if k_eff > 0:
            u_upper = pd.Series(np.where(elig, np.inf, 0.0), index=t_coords)
            u = m.add_variables(lower=0.0, upper=u_upper, coords=[t_coords], name="ircr_u")
            tau = m.add_variables(lower=0.0, name="ircr_tau")
            m.add_constraints(
                u.isel(t=elig_pos) - g.isel(t=elig_pos) + tau >= 0,
                name="ircr_topk",
            )
            obj = obj + ircr_price_per_kwh * (k_eff * tau + u.isel(t=elig_pos).sum())

    if demand_groups is not None and demand_cost_per_kwh is not None:
        groups = np.asarray(demand_groups, dtype=int)
        costs = np.asarray(demand_cost_per_kwh, dtype=float)
        live = [k for k in range(len(costs)) if costs[k] > 0.0 and (groups == k).any()]
        if live:
            peak = m.add_variables(lower=0.0, coords=[pd.Index(live, name="dg")], name="demand_peak")
            for k in live:
                pos = np.where(groups == k)[0]
                m.add_constraints(peak.sel(dg=k) - g.isel(t=pos) >= 0, name=f"demand_cap_{k}")
            obj = obj + (pd.Series(costs[live], index=pd.Index(live, name="dg")) * peak).sum()

    m.add_objective(obj)

    status, condition = m.solve(solver_name="highs")
    if condition != "optimal":
        # Dual simplex occasionally fails postsolve on these ill-conditioned
        # LPs (tiny tie-breaker/IRCR costs + saw-tooth bounds trip the
        # "excessively small costs/row bounds" warnings). The interior-point
        # method with crossover is far more robust here; retry once before
        # giving up so a single bad cell can't kill the whole project sweep.
        status, condition = m.solve(
            solver_name="highs", solver="ipm", run_crossover="on"
        )
    if condition != "optimal":
        diag = (
            f"n={n} load[min={np.nanmin(load_arr) if n else float('nan'):.3g},"
            f"max={np.nanmax(load_arr) if n else float('nan'):.3g},"
            f"nan={int(np.isnan(load_arr).sum())}] "
            f"solar[min={np.nanmin(solar_arr) if n else float('nan'):.3g},"
            f"max={np.nanmax(solar_arr) if n else float('nan'):.3g},"
            f"nan={int(np.isnan(solar_arr).sum())}] "
            f"cfg[power_kw={cfg.power_kw},energy_kwh={cfg.energy_kwh},"
            f"soc=[{soc_min_kwh:.3g},{soc_max_kwh:.3g}],p_kwh={p_kwh:.3g},"
            f"g_max={g_max:.3g},export_cap={export_cap:.3g}]"
        )
        raise RuntimeError(
            f"BESS dispatch LP did not solve to optimality "
            f"(status={status!r}, condition={condition!r}). {diag}"
        )

    c_vals = c.solution.to_pandas().values
    d_vals = d.solution.to_pandas().values
    g_vals = g.solution.to_pandas().values
    x_vals = x.solution.to_pandas().values
    s_vals = s.solution.to_pandas().values
    curt_vals = curt.solution.to_pandas().values

    return DispatchResult(
        charge_kwh=pd.Series(c_vals, index=idx, name="bess_charge_kwh"),
        discharge_kwh=pd.Series(d_vals, index=idx, name="bess_discharge_kwh"),
        soc_kwh=pd.Series(s_vals, index=idx, name="bess_soc_kwh"),
        grid_import_kwh=pd.Series(g_vals, index=idx, name="grid_import_kwh"),
        grid_export_kwh=pd.Series(x_vals, index=idx, name="grid_export_kwh"),
        curtailed_kwh=pd.Series(curt_vals, index=idx, name="curtailed_kwh"),
    )
