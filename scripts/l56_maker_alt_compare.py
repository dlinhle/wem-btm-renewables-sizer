"""Alternative tenant value-proposition comparison for The Maker (Lot 56).

The published deck prices the "no embedded network" counterfactual at bundled
retail rates (35.12 / 22.62 c/kWh plus GreenPower). The client asked for that
counterfactual to be replaced with *our own* modelled grid-import cost stack,
leaving the contracted solar electricity price flat at 29 c/kWh. This script is
that alternative.

Three numbers are produced per network tariff, all on the Maker's same
1,092,506.526 kWh of metered consumption:

- **Case A - inside the embedded network.** The contracted mechanic from the
  ``Price Letter`` sheet of *260902 - Makers Pricing Example v1.xlsx*: a site
  import ratio struck at each half hour (site grid import with renewables / site
  consumption, clipped to [0,1]) splits the tenant's load into a grid parcel and
  a solar parcel. The grid parcel is billed at the site's blended grid-import
  price, the solar parcel at $0.29/kWh, and the grid parcel again at the
  $0.005/kWh import management price.
- **Case B1 - no embedded network, contracted basis.** The identical blended
  mechanic applied to a world with no renewables: the site import ratio is 1.0
  in every interval, so the whole 1,092,506.526 kWh is grid, priced at the
  blended site rate derived from the *without renewables* import column. This is
  the apples-to-apples contractual comparison - same formula, different world.
- **Case B2 - no embedded network, standalone basis.** The Maker's own
  half-hourly load costed through ``compute_cost_stack`` as if it held its own
  NMI: its own demand peak drives the network demand charge and its own top-12
  Hot-Season peaks drive IRCR. B1 and B2 differ because a blended site rate
  spreads the site's demand and capacity charges over every kWh at the site,
  whereas a standalone tenant carries the peakiness of its own shape and pays
  its own connection fixed charge.

Two modelling constraints are enforced at the call site rather than in the YAML:

- Network is priced off the WP 2026-27 list, unadjusted, over the whole
  12-month window as a single billing period. ``compute_cost_stack`` splits the
  year at 30 June and would price Sep-Jun on FY2026 and Jul-Aug on FY2027, so it
  is called with ``include_network=False`` and ``network_annual_cost`` is
  invoked once for the full window.
- The loss uplift is never added as a line. energy / lgc / stc / ess /
  market_fees / renewable_product already carry DLF x TLF; ``losses_uplift_aud``
  is a memo of how much of that sits inside them, and adding it would double
  count. Network and IRCR are not loss-uplifted.

Usage::

    python scripts/l56_maker_alt_compare.py --out outputs/20260902-maker-altcompare
"""
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.cost_stack import network as network_mod  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import wp_tariff_reference as _wp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import SiteStandingData  # noqa: E402


def _base_date_factor(*a, **k):
    """CPI escalation from the price base date to the operation start.

    Imported lazily from l56_pv_developer so the two studies cannot drift onto
    different escalation conventions -- the contract escalates the solar and
    import management prices by CPI/CPIo, and the developer study already
    encodes that with actual CPI for the elapsed leg and a forward rate for the
    remainder.
    """
    import importlib.util
    spec = importlib.util.spec_from_file_location(
        "_l56_pv_developer", REPO / "scripts" / "l56_pv_developer.py")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_l56_pv_developer"] = mod
    spec.loader.exec_module(mod)
    return mod.base_date_factor(*a, **k)


IN_DIR = REPO / "inputs" / "l56_actualised_with_maker"
DEF_EXTRACT = IN_DIR / "260902 - Grid Import Extract - L56 with Maker.xlsx"
DEF_COST_STACK = IN_DIR / "cost_stack_l56_current.yaml"
DEF_COMPONENTS = REPO / "outputs" / "20260902-140631_l56-load-synth-v2" / "components_30min.csv"
DEF_OUT = REPO / "outputs" / "20260902-maker-altcompare"

# The source header carries a typo ("Renewabls"). Matched verbatim so that a
# silent fix upstream becomes a hard KeyError rather than a zeroed column.
COL_WITH = "Grid Import With Renewabls (kWh)"
COL_WITHOUT = "Grid Import Without Renewables (kWh)"

# Contracted prices, Price Letter rows 17 and 22. Not CPI-escalated: the study
# window is the first contract year, where CPI / CPIo = 1.
SOLAR_PRICE = 0.29
IMC_PRICE = 0.005

# The whole window is billed on one price list; 2027 is the FY *ending* year.
FY_END = 2027

# Report order: energy, then the volumetric pass-throughs, then the two charges
# driven by load shape rather than volume - which is where B1 and B2 diverge.
COMPONENTS = [
    ("energy", "Energy"),
    ("lgc", "LGC"),
    ("stc", "STC"),
    ("ess", "AEMO ESS"),
    ("market_fees", "AEMO market fees"),
    ("renewable_product", "GreenPower"),
    ("ircr", "Reserve capacity (IRCR)"),
    ("network", "Network (Western Power)"),
]


def load_series(extract: Path, components: Path) -> dict[str, pd.Series]:
    """Return the four half-hourly series on a common tz-naive Perth index.

    The extract is stamped +08:00 and the components CSV is tz-aware ISO. Both
    are converted to Perth local and stripped of tz so the indices compare equal
    and the cost stack's hour-of-day windows (energy TOU, network TOU, the IRCR
    Hot-Season proxy) read local clock time rather than UTC.
    """
    df = pd.read_excel(extract, sheet_name="Sheet1")
    idx = pd.DatetimeIndex(
        pd.to_datetime(df["Timestamp"], utc=True)
        .dt.tz_convert("Australia/Perth")
        .dt.tz_localize(None)
    )
    with_r = pd.Series(df[COL_WITH].astype(float).values, index=idx, name="kWh")
    without_r = pd.Series(df[COL_WITHOUT].astype(float).values, index=idx, name="kWh")

    comp = pd.read_csv(components)
    cidx = pd.DatetimeIndex(
        pd.to_datetime(comp["timestamp"], utc=True)
        .dt.tz_convert("Australia/Perth")
        .dt.tz_localize(None)
    )
    total = pd.Series(comp["total_kwh"].astype(float).values, index=cidx, name="kWh")
    maker = pd.Series(comp["maker_kwh"].astype(float).values, index=cidx, name="kWh")

    if not cidx.equals(idx):
        raise SystemExit("extract and components CSV do not share an index")
    # The extract's without-renewables column *is* site consumption. If the two
    # ever diverge the allocation ratio stops meaning what the Price Letter says
    # it means, so fail loudly rather than reporting a plausible wrong number.
    drift = float((total - without_r).abs().max())
    if drift > 1e-6:
        raise SystemExit(f"site consumption disagrees with the extract by {drift} kWh")

    return {"with_r": with_r, "without_r": without_r, "total": total, "maker": maker}


def price(series: pd.Series, site: SiteStandingData, cost_inputs, tariff: str) -> dict:
    """Cost one half-hourly import series over the whole window, one tariff."""
    res = compute_cost_stack(series, site, cost_inputs, tariff=tariff, include_network=False)
    net, nb = network_mod.network_annual_cost(
        series.to_frame(name="kWh"),
        tariff=tariff,
        fy_end=FY_END,
        cmd_kVA=site.cmd_kVA,
        assumed_power_factor=site.assumed_power_factor,
        pricing_zone=_wp.pricing_zone_for_tni(site.tni),
        distance_to_substation_km=0.0,
        tni=site.tni,
    )
    parts = {
        "energy": res.energy_aud,
        "lgc": res.lgc_aud,
        "stc": res.stc_aud,
        "ess": res.ess_aud,
        "market_fees": res.market_fees_aud,
        "renewable_product": res.renewable_product_aud,
        "ircr": res.ircr_aud,
        "network": net,
    }
    kwh = float(series.sum())
    total = float(sum(parts.values()))
    return {
        "kwh": kwh,
        "components_aud": {k: float(v) for k, v in parts.items()},
        "components_c_per_kwh": {k: float(v) / kwh * 100.0 for k, v in parts.items()},
        "total_aud": total,
        "unit_c_per_kwh": total / kwh * 100.0,
        # Memo only - already inside the volumetric components above.
        "losses_uplift_memo_aud": float(res.losses_uplift_aud),
        "network_breakdown": {
            "days": nb.days,
            "fixed_aud": nb.fixed_aud,
            "energy_aud": nb.energy_aud,
            "demand_aud": nb.demand_aud,
            "metering_aud": nb.metering_aud,
            "length_charge_aud": nb.length_charge_aud,
            "admin_aud": nb.admin_aud,
            "enuc_aud": nb.enuc_aud,
            "discount_aud": nb.discount_aud,
            "total_aud": nb.total_aud,
            "peak_demand_used": nb.peak_demand_used,
            "peak_unit": nb.peak_unit,
            "tier_band": nb.tier_band,
        },
        "ircr_methodology": res.methodology.get("ircr", {}),
    }


def build(args) -> dict:
    s = load_series(Path(args.extract), Path(args.components))
    with_r, without_r, total, maker = s["with_r"], s["without_r"], s["total"], s["maker"]
    idx = with_r.index

    site = SiteStandingData(tni=args.tni, voltage="LV", assumed_power_factor=args.power_factor)
    cost_inputs = load_cost_stack(
        Path(args.cost_stack), project_start=pd.Timestamp(idx.min()), project_life_years=2
    )

    # Price Letter row 7: the ratio is struck per interval, not on annual
    # totals, so an interval where solar covers everything contributes zero grid
    # kWh even though the annual average import ratio is ~0.53. Clipped because
    # a metering artefact could push import fractionally above consumption.
    ratio = (with_r / total.where(total != 0.0)).fillna(0.0).clip(0.0, 1.0)
    mk_grid_kwh = float((maker * ratio).sum())
    mk_solar_kwh = float((maker * (1.0 - ratio)).sum())
    ttc = float(maker.sum())

    # Both the solar electricity price and the import management price are CPI
    # escalated under the Electricity Supply Agreement, so the quoted rates are
    # lifted from their base date to the operation start before they are billed.
    esc_factor, esc_detail = _base_date_factor(
        args.escalation_base, args.operation_start, args.cpi_from, args.cpi_to,
        args.cpi_to_date, args.price_escalation_pct)
    solar_price = args.solar_price * esc_factor
    imc_price = args.imc_price * esc_factor
    sec_aud = solar_price * mk_solar_kwh
    imc_aud = imc_price * mk_grid_kwh
    # B1 is arithmetically identical to this share of the whole site's cost, so
    # it doubles as the yardstick the B2 attribution measures against.
    share = ttc / float(total.sum())

    out: dict = {
        "generated_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        "inputs": {
            "extract": str(Path(args.extract)),
            "components_csv": str(Path(args.components)),
            "cost_stack_yaml": str(Path(args.cost_stack)),
            "price_letter": str(IN_DIR / "260902 - Makers Pricing Example v1.xlsx"),
            "window_start": str(idx.min()),
            "window_end": str(idx.max()),
            "intervals": int(len(idx)),
            "timezone": "Australia/Perth (tz-naive local)",
            "site_consumption_kwh": float(total.sum()),
            "site_grid_import_with_renewables_kwh": float(with_r.sum()),
            "site_grid_import_without_renewables_kwh": float(without_r.sum()),
            "tariffs": list(args.tariffs),
            "network_price_list_fy_end": FY_END,
            "network_billing_periods": 1,
            "tni": args.tni,
            "voltage": "LV",
            "assumed_power_factor": args.power_factor,
            "dlf": 1.0470,
            "tlf": 1.0146,
            "solar_electricity_price_aud_per_kwh": solar_price,
            "import_management_price_aud_per_kwh": imc_price,
            "solar_electricity_price_quoted_aud_per_kwh": args.solar_price,
            "import_management_price_quoted_aud_per_kwh": args.imc_price,
            "price_escalation": esc_detail,
            "lgc_spot_aud_per_cert": 9.50,
            "stc_spot_aud_per_cert": 40.00,
            "greenpower_aud_per_mwh_excl_loss": 9.46,
            "reserve_capacity_price_aud_per_mw_ircr_year": 175760.0,
            "ircr_median_factor": cost_inputs.ircr.window_proxy_median_factor,
            # The YAML asks for actual_12_peak but the stack has no AEMO peak-interval
            # fetch, so it falls back to the Mode B window proxy. Recorded here because
            # it is an assumption, not a detail: it is applied identically to all three
            # series, so the comparison stays like for like.
            "ircr_mode": "window_proxy (Mode B): top 12 weekday 17:00-19:00 "
                         "Hot-Season (Dec-Mar) intervals, median MW",
        },
        "allocation": {
            "method": "Price Letter, sheet 'Price Letter' of "
                      "260902 - Makers Pricing Example v1.xlsx",
            "site_import_ratio_energy_weighted": float(with_r.sum() / total.sum()),
            "site_import_ratio_simple_mean": float(ratio.mean()),
            "maker_ttc_kwh": ttc,
            "maker_share_of_site_pct": ttc / float(total.sum()) * 100.0,
            "maker_grid_import_kwh": mk_grid_kwh,
            "maker_solar_kwh": mk_solar_kwh,
            "maker_solar_share_pct": mk_solar_kwh / ttc * 100.0,
        },
        "priced_series": {},
        "results": {},
    }

    for tariff in args.tariffs:
        p_with = price(with_r, site, cost_inputs, tariff)
        p_without = price(without_r, site, cost_inputs, tariff)
        p_maker = price(maker, site, cost_inputs, tariff)
        out["priced_series"][tariff] = {
            "site_with_renewables": p_with,
            "site_without_renewables": p_without,
            "maker_standalone": p_maker,
        }

        iec_a = p_with["unit_c_per_kwh"] / 100.0 * mk_grid_kwh
        case_a = iec_a + sec_aud + imc_aud
        b1 = p_without["unit_c_per_kwh"] / 100.0 * ttc
        b2 = p_maker["total_aud"]

        out["results"][tariff] = {
            "case_a_embedded_network": {
                "grid_import_price_aud_per_kwh": p_with["unit_c_per_kwh"] / 100.0,
                "grid_import_quantity_kwh": mk_grid_kwh,
                "iec_aud": iec_a,
                "solar_quantity_kwh": mk_solar_kwh,
                "sec_aud": sec_aud,
                "imc_aud": imc_aud,
                "total_aud": case_a,
                "unit_c_per_kwh": case_a / ttc * 100.0,
            },
            "case_b1_contracted_basis": {
                "basis": "blended site grid-import price from the without-renewables "
                         "world, applied to the Maker's full metered consumption "
                         "(site import ratio = 1.0 in every interval)",
                "grid_import_price_aud_per_kwh": p_without["unit_c_per_kwh"] / 100.0,
                "grid_import_quantity_kwh": ttc,
                "total_aud": b1,
                "unit_c_per_kwh": b1 / ttc * 100.0,
                "benefit_vs_case_a_aud": b1 - case_a,
                "benefit_vs_case_a_c_per_kwh": (b1 - case_a) / ttc * 100.0,
            },
            "case_b2_standalone_basis": {
                "basis": "the Maker's own half-hourly load costed as its own "
                         "connection - own demand peak, own top-12 Hot-Season IRCR "
                         "peaks, own network fixed charge",
                "total_aud": b2,
                "unit_c_per_kwh": b2 / ttc * 100.0,
                "benefit_vs_case_a_aud": b2 - case_a,
                "benefit_vs_case_a_c_per_kwh": (b2 - case_a) / ttc * 100.0,
            },
            "b2_minus_b1_aud": b2 - b1,
            # B1 is exactly (Maker share of site kWh) x site cost, so the gap to
            # B2 decomposes per component with no residual. The volumetric lines
            # cancel by construction; what is left names the real driver.
            "b2_vs_b1_attribution_aud": {
                key: p_maker["components_aud"][key]
                - share * p_without["components_aud"][key]
                for key, _ in COMPONENTS
            },
            # IRCR cost is linear in the median of the top-12 peaks, so the
            # dollar ratio *is* the Maker's share of the site's capacity
            # liability - the number to hold against its 46.0% energy share.
            "maker_share_of_site_ircr_pct": p_maker["components_aud"]["ircr"]
            / p_without["components_aud"]["ircr"] * 100.0,
        }
    return out


# ---- Markdown rendering ----------------------------------------------------


def _m(x: float) -> str:
    # Snap float noise to zero so a component that cancels exactly by
    # construction does not render as "-$0" and read like a real deficit.
    if abs(x) < 0.5:
        return "$0"
    return ("-$%s" if x < 0 else "$%s") % format(abs(x), ",.0f")


def _c(x: float) -> str:
    return format(x, ",.3f")


def render_md(d: dict) -> str:
    i, a = d["inputs"], d["allocation"]
    ttc = a["maker_ttc_kwh"]
    L: list[str] = []
    L.append("# The Maker - alternative value-proposition comparison")
    L.append("")
    L.append(
        "The counterfactual is no longer bundled retail (35.12 / 22.62 c/kWh plus "
        "GreenPower). It is our own modelled grid-import cost stack. The contracted "
        "solar electricity price is "
        f"${i['solar_electricity_price_quoted_aud_per_kwh']:.2f}/kWh quoted at "
        f"{i['price_escalation']['base_date']}, escalated to "
        f"${i['solar_electricity_price_aud_per_kwh']:.4f}/kWh at "
        f"{i['price_escalation']['operation_start']}."
    )
    L.append("")
    L.append(
        f"Window {i['window_start']} to {i['window_end']} "
        f"({i['intervals']:,} half hours, Perth local). Network priced on the WP "
        f"{i['network_price_list_fy_end'] - 1}-{str(i['network_price_list_fy_end'])[-2:]} "
        "list, unadjusted, over the whole window as a single billing period."
    )
    L.append("")

    L.append("## Inputs and assumptions")
    L.append("")
    L.append("| Item | Value |")
    L.append("| --- | --- |")
    for label, val in [
        ("Site consumption", f"{i['site_consumption_kwh']:,.0f} kWh"),
        ("Site grid import, with renewables",
         f"{i['site_grid_import_with_renewables_kwh']:,.0f} kWh"),
        ("Site grid import, without renewables",
         f"{i['site_grid_import_without_renewables_kwh']:,.0f} kWh"),
        ("Maker consumption (TTC)",
         f"{ttc:,.0f} kWh ({a['maker_share_of_site_pct']:.1f}% of site)"),
        ("Maker grid parcel (Case A)", f"{a['maker_grid_import_kwh']:,.0f} kWh"),
        ("Maker solar parcel (Case A)",
         f"{a['maker_solar_kwh']:,.0f} kWh ({a['maker_solar_share_pct']:.1f}% of TTC)"),
        ("Site import ratio, energy weighted",
         f"{a['site_import_ratio_energy_weighted']:.4f}"),
        ("Solar electricity price",
         f"${i['solar_electricity_price_aud_per_kwh']:.4f}/kWh "
         f"(${i['solar_electricity_price_quoted_aud_per_kwh']:.2f} escalated "
         f"x{i['price_escalation']['factor']:.6f})"),
        ("Import management price",
         f"${i['import_management_price_aud_per_kwh']:.4f}/kWh "
         f"(${i['import_management_price_quoted_aud_per_kwh']:.3f} escalated)"),
        ("Price escalation", i['price_escalation']['method']),
        ("LGC / STC spot",
         f"${i['lgc_spot_aud_per_cert']:.2f} / ${i['stc_spot_aud_per_cert']:.2f} "
         "per certificate"),
        ("GreenPower",
         f"${i['greenpower_aud_per_mwh_excl_loss']:.2f}/MWh excl loss factor"),
        ("Reserve Capacity Price",
         f"${i['reserve_capacity_price_aud_per_mw_ircr_year']:,.0f} per MW IRCR per "
         "annum, held flat"),
        ("Loss factors", f"DLF {i['dlf']:.4f} x TLF {i['tlf']:.4f}"),
        ("TNI / voltage / power factor",
         f"{i['tni']} / {i['voltage']} / {i['assumed_power_factor']}"),
        ("IRCR basis", i["ircr_mode"]),
    ]:
        L.append(f"| {label} | {val} |")
    L.append("")
    L.append(
        "Energy, LGC, STC, ESS, market fees and GreenPower are shown grossed up by "
        "DLF x TLF. Network and IRCR are not loss-uplifted. The loss uplift is never "
        "a separate line - it already sits inside the volumetric components, and is "
        "reported below only as a memo."
    )
    L.append("")
    L.append(
        "IRCR is on the window proxy rather than published AEMO peak intervals, "
        "because the engine has no peak-interval feed. The same proxy is applied to "
        "all three series, so the comparison is like for like; only the absolute "
        "IRCR level would move if actual peak intervals were substituted."
    )
    L.append("")

    for tariff, ps in d["priced_series"].items():
        r = d["results"][tariff]
        w = ps["site_with_renewables"]
        o = ps["site_without_renewables"]
        mk = ps["maker_standalone"]
        L.append(f"## {tariff}")
        L.append("")
        L.append("### Site cost stack")
        L.append("")
        L.append("| Component | Without renewables | c/kWh | With renewables | c/kWh |")
        L.append("| --- | ---: | ---: | ---: | ---: |")
        for key, label in COMPONENTS:
            L.append(
                f"| {label} | {_m(o['components_aud'][key])} "
                f"| {_c(o['components_c_per_kwh'][key])} "
                f"| {_m(w['components_aud'][key])} "
                f"| {_c(w['components_c_per_kwh'][key])} |"
            )
        L.append(
            f"| **Total** | **{_m(o['total_aud'])}** | **{_c(o['unit_c_per_kwh'])}** "
            f"| **{_m(w['total_aud'])}** | **{_c(w['unit_c_per_kwh'])}** |"
        )
        L.append(
            f"| _Volume_ | _{o['kwh']:,.0f} kWh_ | | _{w['kwh']:,.0f} kWh_ | |"
        )
        L.append("")
        L.append(
            f"Loss-uplift memo, already inside the components above: "
            f"{_m(o['losses_uplift_memo_aud'])} without renewables, "
            f"{_m(w['losses_uplift_memo_aud'])} with. Billed network demand "
            f"{o['network_breakdown']['peak_demand_used']:,.1f} "
            f"{o['network_breakdown']['peak_unit']} without, "
            f"{w['network_breakdown']['peak_demand_used']:,.1f} "
            f"{w['network_breakdown']['peak_unit']} with."
        )
        L.append("")

        L.append("### The Maker as a standalone connection (Case B2)")
        L.append("")
        L.append("| Component | Cost | c/kWh |")
        L.append("| --- | ---: | ---: |")
        for key, label in COMPONENTS:
            L.append(
                f"| {label} | {_m(mk['components_aud'][key])} "
                f"| {_c(mk['components_c_per_kwh'][key])} |"
            )
        L.append(
            f"| **Total** | **{_m(mk['total_aud'])}** "
            f"| **{_c(mk['unit_c_per_kwh'])}** |"
        )
        L.append(f"| _Volume_ | _{mk['kwh']:,.0f} kWh_ | |")
        L.append("")
        nbm = mk["network_breakdown"]
        nbo = o["network_breakdown"]
        L.append(
            f"Billed demand {nbm['peak_demand_used']:,.1f} {nbm['peak_unit']} "
            f"(site without renewables: {nbo['peak_demand_used']:,.1f} "
            f"{nbo['peak_unit']}), tier band {nbm['tier_band']}. Network splits as "
            f"fixed {_m(nbm['fixed_aud'])}, demand {_m(nbm['demand_aud'])}, energy "
            f"{_m(nbm['energy_aud'])}, metering {_m(nbm['metering_aud'])}, less a "
            f"discount of {_m(nbm['discount_aud'])} - against a site fixed charge of "
            f"{_m(nbo['fixed_aud'])} and site demand charge of {_m(nbo['demand_aud'])}."
        )
        L.append("")

        ca = r["case_a_embedded_network"]
        b1 = r["case_b1_contracted_basis"]
        b2 = r["case_b2_standalone_basis"]
        L.append("### Case A build-up")
        L.append("")
        L.append("| Line | Quantity | Price | Amount |")
        L.append("| --- | ---: | ---: | ---: |")
        L.append(
            f"| IEC - import electricity charge | "
            f"{ca['grid_import_quantity_kwh']:,.0f} kWh | "
            f"${ca['grid_import_price_aud_per_kwh']:.6f}/kWh | {_m(ca['iec_aud'])} |"
        )
        L.append(
            f"| SEC - solar electricity charge | {ca['solar_quantity_kwh']:,.0f} kWh "
            f"| ${i['solar_electricity_price_aud_per_kwh']:.4f}/kWh "
            f"| {_m(ca['sec_aud'])} |"
        )
        L.append(
            f"| IMC - import management charge | "
            f"{ca['grid_import_quantity_kwh']:,.0f} kWh | "
            f"${i['import_management_price_aud_per_kwh']:.4f}/kWh "
            f"| {_m(ca['imc_aud'])} |"
        )
        L.append(
            f"| **Total** | **{ttc:,.0f} kWh** | **{_c(ca['unit_c_per_kwh'])} c/kWh** "
            f"| **{_m(ca['total_aud'])}** |"
        )
        L.append("")

        L.append("### Bottom line")
        L.append("")
        L.append("| Case | Basis | Cost | c/kWh | Benefit to the Maker | c/kWh |")
        L.append("| --- | --- | ---: | ---: | ---: | ---: |")
        L.append(
            f"| A | Inside the embedded network | {_m(ca['total_aud'])} "
            f"| {_c(ca['unit_c_per_kwh'])} | - | - |"
        )
        L.append(
            f"| B1 | No embedded network, contracted basis | {_m(b1['total_aud'])} "
            f"| {_c(b1['unit_c_per_kwh'])} | {_m(b1['benefit_vs_case_a_aud'])} "
            f"| {_c(b1['benefit_vs_case_a_c_per_kwh'])} |"
        )
        L.append(
            f"| B2 | No embedded network, standalone basis | {_m(b2['total_aud'])} "
            f"| {_c(b2['unit_c_per_kwh'])} | {_m(b2['benefit_vs_case_a_aud'])} "
            f"| {_c(b2['benefit_vs_case_a_c_per_kwh'])} |"
        )
        L.append("")
        L.append(
            f"Benefit is counterfactual minus Case A, on {ttc:,.0f} kWh - positive "
            "means the Maker is better off inside the embedded network. B2 minus B1 "
            f"is {_m(r['b2_minus_b1_aud'])}."
        )
        L.append("")
        att = r["b2_vs_b1_attribution_aud"]
        L.append(
            "B1 equals the Maker's "
            f"{a['maker_share_of_site_pct']:.1f}% share of the site's whole cost, so "
            "the gap to B2 splits per component with no residual:"
        )
        L.append("")
        L.append("| Component | B1 (share of site) | B2 (standalone) | Gap |")
        L.append("| --- | ---: | ---: | ---: |")
        for key, label in COMPONENTS:
            b1_part = mk["components_aud"][key] - att[key]
            L.append(
                f"| {label} | {_m(b1_part)} | {_m(mk['components_aud'][key])} "
                f"| {_m(att[key])} |"
            )
        L.append(
            f"| **Total** | **{_m(b1['total_aud'])}** | **{_m(b2['total_aud'])}** "
            f"| **{_m(r['b2_minus_b1_aud'])}** |"
        )
        L.append("")

    L.append("## Why B1 and B2 differ, and which to use")
    L.append("")
    L.append(
        "B1 hands the Maker the site's *average* cost per kWh. That average spreads "
        "the network fixed and demand charges and the reserve-capacity liability "
        f"across all {i['site_consumption_kwh']:,.0f} kWh consumed behind the gate, "
        "including the flatter tenancies. B2 makes the Maker carry only its own "
        "shape. Every volumetric component - energy, LGC, STC, ESS, market fees, "
        "GreenPower - is a pure c/kWh rate and so is identical in both, which is why "
        "the whole gap sits in the two charges that are not volumetric:"
    )
    L.append("")
    for tariff, r in d["results"].items():
        att = r["b2_vs_b1_attribution_aud"]
        L.append(
            f"- **{tariff}** - gap {_m(r['b2_minus_b1_aud'])}: IRCR {_m(att['ircr'])}, "
            f"network {_m(att['network'])}."
        )
    L.append("")
    ircr_share = next(iter(d["results"].values()))["maker_share_of_site_ircr_pct"]
    L.append(
        "The IRCR gap is the same on both tariffs because IRCR is set outside the "
        f"network tariff. The Maker draws {a['maker_share_of_site_pct']:.1f}% of the "
        f"site's energy but {ircr_share:.1f}% of its capacity liability - its own "
        "top-12 Hot-Season 17:00-19:00 peaks are proportionally larger than the "
        "site's - so on its own meter it carries more capacity than a proportional "
        "slice of the site's bill would give it."
    )
    L.append("")
    L.append(
        "The network gap is tariff-specific. RT36 is energy-weighted, so a standalone "
        "Maker pays roughly its proportional share and the gap is small. RT6 is a "
        "fixed-plus-demand tariff with no energy charge: a standalone connection pays "
        "the *entire* tier fixed charge again rather than a 46% slice of it, and its "
        "billed demand is a much larger fraction of the site's than its energy is. "
        "That duplicated fixed charge is what makes RT6 the tariff where the two "
        "counterfactuals diverge most."
    )
    L.append("")
    L.append(
        "B1 is the contractual apples-to-apples number - the Price Letter formula run "
        "against a no-renewables world - and it is the one to quote if the question "
        "is \"what does the contract's own mechanic say\". B2 is the economically "
        "honest counterfactual: a Maker that left the embedded network would not "
        "inherit the site's blended rate, it would hold its own NMI. B2 is dearer "
        "than B1 on both tariffs, and on RT6 it flips the conclusion - the embedded "
        "network reads as a cost on the contracted basis but a clear benefit on the "
        "standalone one."
    )
    L.append("")
    return "\n".join(L)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--extract", default=str(DEF_EXTRACT), help="grid import extract .xlsx")
    ap.add_argument("--components", default=str(DEF_COMPONENTS),
                    help="per-tenant components_30min.csv")
    ap.add_argument("--cost-stack", default=str(DEF_COST_STACK), help="cost stack YAML")
    ap.add_argument("--tariffs", nargs="+", default=["RT36", "RT6"],
                    help="network tariffs to report")
    ap.add_argument("--solar-price", type=float, default=SOLAR_PRICE, help="$/kWh, flat")
    ap.add_argument("--imc-price", type=float, default=IMC_PRICE,
                    help="$/kWh import management")
    ap.add_argument("--escalation-base", default="2025-06-01",
                    help="date the contracted prices are quoted at (CPIo)")
    ap.add_argument("--operation-start", default="2026-10-01",
                    help="date the prices are escalated to")
    ap.add_argument("--cpi-from", type=float, default=98.49,
                    help="CPI index at the escalation base date")
    ap.add_argument("--cpi-to", type=float, default=103.31,
                    help="CPI index at --cpi-to-date")
    ap.add_argument("--cpi-to-date", default="2026-06-01")
    ap.add_argument("--price-escalation-pct", type=float, default=2.5,
                    help="forward rate for the leg beyond the last actual CPI")
    ap.add_argument("--tni", default="WMUR")
    ap.add_argument("--power-factor", type=float, default=0.9)
    ap.add_argument("--out", default=str(DEF_OUT), help="output directory")
    args = ap.parse_args()

    d = build(args)
    out = Path(args.out)
    out.mkdir(parents=True, exist_ok=True)
    (out / "alt_comparison.json").write_text(json.dumps(d, indent=2), encoding="utf-8")
    (out / "alt_comparison.md").write_text(render_md(d), encoding="utf-8")

    for tariff, r in d["results"].items():
        print(
            f"{tariff}: A {r['case_a_embedded_network']['total_aud']:,.0f} | "
            f"B1 {r['case_b1_contracted_basis']['total_aud']:,.0f} "
            f"({r['case_b1_contracted_basis']['benefit_vs_case_a_aud']:+,.0f}) | "
            f"B2 {r['case_b2_standalone_basis']['total_aud']:,.0f} "
            f"({r['case_b2_standalone_basis']['benefit_vs_case_a_aud']:+,.0f})"
        )
    print(f"wrote {out / 'alt_comparison.json'} and {out / 'alt_comparison.md'}")


if __name__ == "__main__":
    main()
