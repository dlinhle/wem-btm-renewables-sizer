"""Populate the tenant value-proposition deck's slide 4 for one tenant.

Slide 4 compares what the tenant pays buying retail from the grid against what
they pay inside the embedded network. Both sides are rebuilt from the
synthesised site load and the modelled cost stack rather than typed in.

Left column -- no embedded network. Retail bundled rates, unchanged, with the
tenant's own consumption split into peak (08:00-22:00 weekdays) and off-peak.

Right column -- embedded network. The tenant is allocated a share of the solar
and battery output **in each 30-minute interval, pro-rata their share of total
site consumption in that interval**, so the allocation follows the shape of
their load rather than an annual average. The remainder is grid import, priced
at the site's own unit rates from the modelled cost stack.

Prices quoted at an earlier base date are escalated to the operation start
using actual CPI where it is supplied.

    python scripts/gen_maker_tenant_pptx.py \\
        --template <deck>.pptx --components <run>/components_30min.csv \\
        --results <run>/results.json --tenant maker_kwh \\
        --out <run>/deck_RT6.pptx
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

import pandas as pd

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))

from wem_solar_bess_optimiser.cost_stack import network as network_mod  # noqa: E402
from wem_solar_bess_optimiser.cost_stack import wp_tariff_reference as _wp  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.stack import compute_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.cost_stack.yaml_loader import load_cost_stack  # noqa: E402
from wem_solar_bess_optimiser.domain.types import (  # noqa: E402
    BESSConfig, SiteStandingData, SolarConfig,
)
from wem_solar_bess_optimiser.optimiser.year1 import evaluate_year1  # noqa: E402
from wem_solar_bess_optimiser.solar.profile import helioscope_profile  # noqa: E402

# Retail bundled rates on the no-embedded-network side, c/kWh. Unchanged from
# the source deck except GreenPower, which the client restated.
RETAIL_PEAK_C = 35.12
RETAIL_OFFPEAK_C = 22.62
PEAK_START_H, PEAK_END_H = 8, 22          # 08:00-22:00 weekdays
IMPORT_MGMT_C = 0.5                       # unchanged inside the network

# Cost-stack component -> the line it appears on in the deck.
COMPONENT_LINES = [
    ("Energy", ["energy"]),
    ("Environmental (Mandatory)", ["lgc", "stc"]),
    ("100% GreenPower", ["renewable_product"]),
    ("Network", ["network"]),
    ("Reserve Capacity", ["ircr"]),
    ("Market Fees", ["market_fees", "ess"]),
]


def money(x):
    """Negatives read '-$1,234', not '$-1,234'."""
    sign = "-" if x < 0 else ""
    return sign + "$" + format(round(abs(x)), ",.0f")


def kwh(x):
    return format(round(x), ",.0f")


def cents(x, dp=2):
    return format(x, ",.%df" % dp)


def _import_from_extract(path: Path, column: str, index: pd.DatetimeIndex,
                         shift_days: int) -> pd.Series:
    """Read a fixed site grid-import series from an extract workbook.

    Used when the import series is settled outside this script -- signed off
    with the client, say -- so the deck prices exactly that series instead of
    re-running the dispatch and drifting from the agreed numbers.
    """
    ex = pd.read_excel(path, sheet_name=0).dropna(subset=["Timestamp"])
    if len(ex) != len(index):
        raise ValueError("extract has %d intervals, load profile has %d"
                         % (len(ex), len(index)))
    ts = (pd.to_datetime(ex["Timestamp"], utc=True)
          .dt.tz_convert("Australia/Perth").dt.tz_localize(None)
          + pd.Timedelta(days=shift_days))
    if not (pd.DatetimeIndex(ts) == index).all():
        raise ValueError("extract timestamps do not match the load profile")
    return pd.Series(ex[column].astype(float).to_numpy(), index=index)


def tenant_numbers(components_csv: Path, tenant: str, results: dict,
                   yaml_path: Path, tariff: str | None, shift_days: int,
                   ppa_c_at_start: float, greenpower_c_ex_gst: float,
                   import_extract: Path | None = None,
                   import_column: str = "Grid Import With Renewabls (kWh)",
                   network_fy_end: int | None = None,
                   system_kwp: float | None = None) -> dict:
    """Every figure slide 4 needs, from the load and the modelled dispatch.

    With ``import_extract`` the dispatch is not re-run: the site grid-import
    series is read from the extract and only the cost stack is applied.
    ``network_fy_end`` pins the network price list to a single FY across the
    whole window instead of splitting the year at 30 June.
    """
    df = pd.read_csv(components_csv, parse_dates=["timestamp"])
    idx = df["timestamp"].dt.tz_localize(None) + pd.Timedelta(days=shift_days)
    load_site = pd.Series(df["total_kwh"].to_numpy(), index=idx)
    load_ten = pd.Series(df[tenant].to_numpy(), index=idx)

    site = SiteStandingData(tni="X", voltage="LV", assumed_power_factor=0.9)
    ci = load_cost_stack(yaml_path)

    if import_extract is not None:
        if tariff is None:
            raise ValueError("--tariff is required with --import-extract")
        total_kwp = float(system_kwp or 0.0)
        grid_import = _import_from_extract(import_extract, import_column,
                                           pd.DatetimeIndex(idx), shift_days)
        # Network is priced separately when pinned, so one price list spans the
        # whole window; the stack would otherwise split it at the FY boundary.
        pin = network_fy_end is not None
        res = compute_cost_stack(grid_import, site, ci, tariff=tariff,
                                 include_network=not pin)
        network_aud = float(res.network_aud)
        if pin:
            network_aud, _nbd = network_mod.network_annual_cost(
                grid_import.to_frame(name="kWh"), tariff=tariff,
                fy_end=network_fy_end, cmd_kVA=site.cmd_kVA,
                assumed_power_factor=site.assumed_power_factor,
                pricing_zone=_wp.pricing_zone_for_tni(site.tni),
                distance_to_substation_km=0.0, tni=site.tni,
            )
            network_aud = float(network_aud)
        bd = {
            "energy": float(res.energy_aud), "lgc": float(res.lgc_aud),
            "stc": float(res.stc_aud), "ess": float(res.ess_aud),
            "market_fees": float(res.market_fees_aud),
            "renewable_product": float(res.renewable_product_aud),
            "ircr": float(res.ircr_aud), "network": network_aud,
        }
        tariff_used = tariff
    else:
        meta = results["meta"]
        # The tenant draws from the whole installed system, so size it that way.
        total_kwp = float(meta["existing_kwp"]) + float(meta.get("expansion_kwp", 0.0))
        prof = helioscope_profile(int(meta["azimuth"]), target_index=load_site.index)
        solar = SolarConfig(dc_kw=total_kwp, inverter_kw=total_kwp / meta["dc_ac_ratio"],
                            profile_source="user_csv", coupling="AC")
        bess = BESSConfig(energy_kwh=meta["existing_bess_kwh"],
                          power_kw=meta["existing_bess_kw"])
        y1 = evaluate_year1(solar, bess, load_site, prof, site, ci,
                            tariff=tariff or meta["baseline_tariff"], dispatch="lp",
                            pf=0.9, auto_pick_scenario_tariff=False)
        grid_import = y1.grid_import_kwh
        bd = y1.with_system_breakdown
        tariff_used = y1.tariff

    # Renewable delivered to load, per interval, and the tenant's pro-rata cut.
    renewable = (load_site - grid_import).clip(lower=0.0)
    share = (load_ten / load_site.where(load_site > 0)).fillna(0.0).clip(0.0, 1.0)
    ten_renewable = (renewable * share).clip(upper=load_ten)
    ten_grid = (load_ten - ten_renewable).clip(lower=0.0)

    hours = load_ten.index.hour
    weekday = load_ten.index.dayofweek < 5
    peak = weekday & (hours >= PEAK_START_H) & (hours < PEAK_END_H)

    ann = float(load_ten.sum())
    on_pk, off_pk = float(load_ten[peak].sum()), float(load_ten[~peak].sum())
    ten_ren_kwh, ten_grid_kwh = float(ten_renewable.sum()), float(ten_grid.sum())

    # Site unit rates: each cost-stack component over the site's grid import.
    site_import = float(grid_import.sum())
    lines, total_c = [], 0.0
    for label, keys in COMPONENT_LINES:
        c = 100.0 * sum(bd.get(k, 0.0) for k in keys) / site_import
        lines.append((label, c))
        total_c += c

    # --- left column: retail, no embedded network -----------------------
    retail = {
        "annual_kwh": ann, "on_peak_kwh": on_pk, "off_peak_kwh": off_pk,
        "on_peak_pct": 100.0 * on_pk / ann, "off_peak_pct": 100.0 * off_pk / ann,
        "on_peak_c": RETAIL_PEAK_C, "off_peak_c": RETAIL_OFFPEAK_C,
        "greenpower_c": greenpower_c_ex_gst,
        "on_peak_aud": RETAIL_PEAK_C / 100.0 * on_pk,
        "off_peak_aud": RETAIL_OFFPEAK_C / 100.0 * off_pk,
        "greenpower_aud": greenpower_c_ex_gst / 100.0 * ann,
    }
    retail["total_aud"] = (retail["on_peak_aud"] + retail["off_peak_aud"]
                           + retail["greenpower_aud"])
    retail["unit_c"] = 100.0 * retail["total_aud"] / ann

    # --- right column: inside the embedded network ----------------------
    embedded = {
        "annual_kwh": ann, "grid_kwh": ten_grid_kwh, "solar_kwh": ten_ren_kwh,
        "grid_pct": 100.0 * ten_grid_kwh / ann, "solar_pct": 100.0 * ten_ren_kwh / ann,
        "lines": lines, "total_c": total_c,
        "import_aud": total_c / 100.0 * ten_grid_kwh,
        "solar_c": ppa_c_at_start,
        "solar_aud": ppa_c_at_start / 100.0 * ten_ren_kwh,
        "mgmt_c": IMPORT_MGMT_C,
        "mgmt_aud": IMPORT_MGMT_C / 100.0 * ten_grid_kwh,
    }
    embedded["total_aud"] = (embedded["import_aud"] + embedded["solar_aud"]
                             + embedded["mgmt_aud"])
    embedded["unit_c"] = 100.0 * embedded["total_aud"] / ann

    # One interval, fully worked, so a reader can verify the allocation by hand.
    # Pick an interval where BOTH flows are material, so the worked example
    # shows the split rather than a fully-solar or fully-grid half hour.
    busy = (ten_renewable * ten_grid).idxmax()
    example = {
        "timestamp": str(busy),
        "site_load_kwh": float(load_site.loc[busy]),
        "tenant_load_kwh": float(load_ten.loc[busy]),
        "share_pct": 100.0 * float(share.loc[busy]),
        "site_grid_import_kwh": float(grid_import.loc[busy]),
        "site_renewable_kwh": float(renewable.loc[busy]),
        "tenant_renewable_kwh": float(ten_renewable.loc[busy]),
        "tenant_grid_kwh": float(ten_grid.loc[busy]),
    }
    comp_aud = {label: sum(bd.get(k, 0.0) for k in keys)
                for label, keys in COMPONENT_LINES}

    return {
        "tariff": tariff_used, "total_kwp": total_kwp,
        "worked_interval": example,
        "site_component_aud": comp_aud,
        "site_cost_total_aud": float(sum(comp_aud.values())),
        "site_annual_kwh": float(load_site.sum()),
        "site_renewable_kwh": float(renewable.sum()),
        "site_import_kwh": site_import,
        "tenant_share_pct": 100.0 * ann / float(load_site.sum()),
        "retail": retail, "embedded": embedded,
        "benefit_aud": retail["total_aud"] - embedded["total_aud"],
    }


# ---------------------------------------------------------------------------
# Writing back into the deck
# ---------------------------------------------------------------------------

def published_values(template: Path) -> dict:
    """The numbers already on slide 4, so the basis document can show what
    changed rather than asserting the new figures out of nowhere."""
    from pptx import Presentation

    def num(txt):
        t = txt.replace("$", "").replace(",", "").replace("c/kWh", "").strip()
        t = t.replace("%", "")
        try:
            return float(t)
        except ValueError:
            return None

    prs = Presentation(str(template))
    t = {sh.name: sh.table for sh in prs.slides[3].shapes if sh.has_table}
    return {
        "annual_kwh": num(t["Table 4"].cell(1, 1).text),
        "on_peak_kwh": num(t["Table 4"].cell(2, 1).text),
        "off_peak_kwh": num(t["Table 4"].cell(3, 1).text),
        "on_peak_c": num(t["Table 5"].cell(2, 1).text),
        "off_peak_c": num(t["Table 5"].cell(6, 1).text),
        "greenpower_c": num(t["Table 5"].cell(10, 1).text),
        "grid_kwh": num(t["Table 8"].cell(2, 1).text),
        "solar_kwh": num(t["Table 8"].cell(3, 1).text),
        "site_rate_c": num(t["Table 28"].cell(9, 1).text),
        "solar_c": num(t["Table 28"].cell(13, 1).text),
        "mgmt_c": num(t["Table 28"].cell(17, 1).text),
        "retail_total_aud": num(t["Table 29"].cell(0, 2).text),
        "retail_unit_c": num(t["Table 29"].cell(1, 2).text),
        "embedded_total_aud": num(t["Table 31"].cell(0, 2).text),
        "embedded_unit_c": num(t["Table 31"].cell(1, 2).text),
        "benefit_aud": num(t["Table 1"].cell(0, 2).text),
        "components_c": {
            lbl: num(t["Table 28"].cell(row, 1).text)
            for lbl, row in (("Energy", 2), ("Environmental (Mandatory)", 3),
                             ("100% GreenPower", 4), ("Network", 6),
                             ("Reserve Capacity", 7), ("Market Fees", 8))},
    }


def bridge(pub: dict, new: dict) -> list[dict]:
    """Walk from the published benefit to the new one, one change at a time.

    Each step re-prices only what that change touches, so the reader can see
    which input moved the answer rather than being handed a net difference.
    """
    r, e = new["retail"], new["embedded"]
    steps = []
    # Start from the deck as published.
    retail = pub["retail_total_aud"]
    embed = pub["embedded_total_aud"]
    steps.append({"label": "As published in the deck", "retail_aud": retail,
                  "embedded_aud": embed, "benefit_aud": retail - embed,
                  "note": "%s kWh, GreenPower %sc, solar %sc"
                          % (format(pub["annual_kwh"], ",.0f"), pub["greenpower_c"],
                             pub["solar_c"])})

    # 1. consumption and the peak/off-peak split from the synthesised profile
    retail = (pub["on_peak_c"] / 100 * r["on_peak_kwh"]
              + pub["off_peak_c"] / 100 * r["off_peak_kwh"]
              + pub["greenpower_c"] / 100 * r["annual_kwh"])
    embed = (pub["site_rate_c"] / 100 * e["grid_kwh"]
             + pub["solar_c"] / 100 * e["solar_kwh"]
             + pub["mgmt_c"] / 100 * e["grid_kwh"])
    steps.append({"label": "Consumption and allocation from the synthesised profile",
                  "retail_aud": retail, "embedded_aud": embed,
                  "benefit_aud": retail - embed,
                  "note": "%s kWh; solar share %.0f%% (was %.0f%%)"
                          % (format(r["annual_kwh"], ",.0f"), e["solar_pct"],
                             100.0 * pub["solar_kwh"] / pub["annual_kwh"])})

    # 2. GreenPower restated ex-GST on the retail side
    retail = (pub["on_peak_c"] / 100 * r["on_peak_kwh"]
              + pub["off_peak_c"] / 100 * r["off_peak_kwh"]
              + r["greenpower_c"] / 100 * r["annual_kwh"])
    steps.append({"label": "GreenPower restated to %.4fc ex-GST" % r["greenpower_c"],
                  "retail_aud": retail, "embedded_aud": embed,
                  "benefit_aud": retail - embed,
                  "note": "retail falls %s" % money(
                      pub["greenpower_c"] / 100 * r["annual_kwh"]
                      - r["greenpower_c"] / 100 * r["annual_kwh"])})

    # 3. site grid unit rate from the modelled cost stack
    embed = (e["total_c"] / 100 * e["grid_kwh"] + pub["solar_c"] / 100 * e["solar_kwh"]
             + e["mgmt_c"] / 100 * e["grid_kwh"])
    steps.append({"label": "Site grid rate from the modelled cost stack (%.2fc)"
                            % e["total_c"],
                  "retail_aud": retail, "embedded_aud": embed,
                  "benefit_aud": retail - embed,
                  "note": "was %.2fc; capacity and network now spread over a "
                          "smaller residual import" % pub["site_rate_c"]})

    # 4. solar price escalated to the operation start
    embed = e["total_aud"]
    steps.append({"label": "Solar price escalated to %.2fc" % e["solar_c"],
                  "retail_aud": retail, "embedded_aud": embed,
                  "benefit_aud": retail - embed,
                  "note": "%sc quoted at the base date, +%.2f%% to energisation"
                          % (pub["solar_c"], 100.0 * (e["solar_c"] / pub["solar_c"] - 1))})
    return steps


def set_cell(table, row, col, text):
    """Replace a cell's text, keeping the run's formatting."""
    cell = table.cell(row, col)
    para = cell.text_frame.paragraphs[0]
    if para.runs:
        para.runs[0].text = text
        for extra in para.runs[1:]:
            extra.text = ""
    else:
        para.add_run().text = text


def populate(template: Path, out: Path, d: dict, label: str) -> None:
    from pptx import Presentation

    prs = Presentation(str(template))
    slide = prs.slides[3]
    tables = {sh.name: sh.table for sh in slide.shapes if sh.has_table}
    r, e = d["retail"], d["embedded"]

    # Table 4 -- retail consumption split
    t = tables["Table 4"]
    set_cell(t, 1, 1, kwh(r["annual_kwh"]));      set_cell(t, 1, 2, "100%")
    set_cell(t, 2, 1, kwh(r["on_peak_kwh"]));     set_cell(t, 2, 2, "%.0f%%" % r["on_peak_pct"])
    set_cell(t, 3, 1, kwh(r["off_peak_kwh"]));    set_cell(t, 3, 2, "%.0f%%" % r["off_peak_pct"])

    # Table 5 -- retail charges
    t = tables["Table 5"]
    set_cell(t, 2, 1, cents(r["on_peak_c"]))
    set_cell(t, 3, 1, kwh(r["on_peak_kwh"]));     set_cell(t, 4, 2, money(r["on_peak_aud"]))
    set_cell(t, 6, 1, cents(r["off_peak_c"]))
    set_cell(t, 7, 1, kwh(r["off_peak_kwh"]));    set_cell(t, 8, 2, money(r["off_peak_aud"]))
    set_cell(t, 10, 1, cents(r["greenpower_c"], 4))
    set_cell(t, 11, 1, kwh(r["annual_kwh"]));     set_cell(t, 12, 2, money(r["greenpower_aud"]))

    # Table 8 -- embedded allocation
    t = tables["Table 8"]
    set_cell(t, 1, 1, kwh(e["annual_kwh"]));      set_cell(t, 1, 2, "100%")
    set_cell(t, 2, 1, kwh(e["grid_kwh"]));        set_cell(t, 2, 2, "%.0f%%" % e["grid_pct"])
    set_cell(t, 3, 1, kwh(e["solar_kwh"]));       set_cell(t, 3, 2, "%.0f%%" % e["solar_pct"])

    # Table 28 -- embedded charges. Component rows sit at 2..4 and 6..8.
    t = tables["Table 28"]
    for row, (_label, c) in zip((2, 3, 4, 6, 7, 8), e["lines"]):
        set_cell(t, row, 1, cents(c))
    set_cell(t, 9, 1, cents(e["total_c"]))
    set_cell(t, 10, 1, kwh(e["grid_kwh"]));       set_cell(t, 11, 2, money(e["import_aud"]))
    set_cell(t, 13, 1, cents(e["solar_c"]))
    set_cell(t, 14, 1, kwh(e["solar_kwh"]));      set_cell(t, 15, 2, money(e["solar_aud"]))
    set_cell(t, 17, 1, cents(e["mgmt_c"]))
    set_cell(t, 18, 1, kwh(e["grid_kwh"]));       set_cell(t, 19, 2, money(e["mgmt_aud"]))

    # Totals and benefit
    set_cell(tables["Table 29"], 0, 2, money(r["total_aud"]))
    set_cell(tables["Table 29"], 1, 2, "%s c/kWh" % cents(r["unit_c"]))
    set_cell(tables["Table 31"], 0, 2, money(e["total_aud"]))
    set_cell(tables["Table 31"], 1, 2, "%s c/kWh" % cents(e["unit_c"]))
    set_cell(tables["Table 1"], 0, 2, money(d["benefit_aud"]))

    # Name the network tariff on the embedded column heading.
    for sh in slide.shapes:
        if sh.name == "TextBox 35" and sh.has_text_frame:
            para = sh.text_frame.paragraphs[-1]
            if para.runs:
                para.runs[-1].text = para.runs[-1].text.rstrip() + " – %s" % label

    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--template", type=Path, required=True)
    p.add_argument("--components", type=Path, required=True)
    p.add_argument("--results", type=Path, default=None,
                   help="sizing results.json; not needed with --import-extract")
    p.add_argument("--yaml", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--tenant", default="maker_kwh")
    p.add_argument("--tariff", default=None, help="force one tariff, e.g. RT36")
    p.add_argument("--label", default=None, help="tariff name for the slide heading")
    p.add_argument("--expansion-kwp", type=float, default=0.0)
    p.add_argument("--shift-days", type=int, default=0)
    p.add_argument("--ppa-c", type=float, required=True,
                   help="solar electricity price at the operation start, c/kWh")
    p.add_argument("--greenpower-c-inc-gst", type=float, default=0.6330)
    p.add_argument("--import-extract", type=Path, default=None,
                   help="workbook holding the settled site grid-import series; "
                        "skips the dispatch and prices this series instead")
    p.add_argument("--import-column", default="Grid Import With Renewabls (kWh)",
                   help="column in --import-extract to price")
    p.add_argument("--network-fy-end", type=int, default=None,
                   help="pin the network price list to this FY across the whole "
                        "window (2027 = WP 2026-27), instead of splitting at 30 June")
    p.add_argument("--system-kwp", type=float, default=None,
                   help="installed solar for the heading, when --import-extract "
                        "means there is no sizing run to read it from")
    p.add_argument("--json-out", type=Path, default=None,
                   help="write the full workings, for the basis document")
    a = p.parse_args(argv)

    if a.results is not None:
        results = json.loads(a.results.read_text(encoding="utf-8"))
        results["meta"]["expansion_kwp"] = a.expansion_kwp
    elif a.import_extract is None:
        p.error("--results is required unless --import-extract is given")
    else:
        results = {"meta": {}}
    gp_ex = a.greenpower_c_inc_gst / 1.1          # deck rates are GST-exclusive

    d = tenant_numbers(a.components, a.tenant, results, a.yaml, a.tariff,
                       a.shift_days, a.ppa_c, gp_ex,
                       import_extract=a.import_extract,
                       import_column=a.import_column,
                       network_fy_end=a.network_fy_end,
                       system_kwp=a.system_kwp)
    d["published"] = published_values(a.template)
    d["bridge"] = bridge(d["published"], d)
    d["inputs"] = {
        "tenant": a.tenant, "template": a.template.name,
        "components_csv": str(a.components), "results": str(a.results),
        "import_extract": str(a.import_extract) if a.import_extract else None,
        "import_column": a.import_column if a.import_extract else None,
        "network_fy_end": a.network_fy_end,
        "yaml": str(a.yaml), "tariff_forced": a.tariff,
        "expansion_kwp": a.expansion_kwp, "shift_days": a.shift_days,
        "ppa_c_at_start": a.ppa_c, "greenpower_c_inc_gst": a.greenpower_c_inc_gst,
        "greenpower_c_ex_gst": gp_ex, "gst_divisor": 1.1,
        "retail_peak_c": RETAIL_PEAK_C, "retail_offpeak_c": RETAIL_OFFPEAK_C,
        "peak_window": "%02d:00-%02d:00 weekdays" % (PEAK_START_H, PEAK_END_H),
        "import_management_c": IMPORT_MGMT_C,
    }
    populate(a.template, a.out, d, a.label or d["tariff"])
    if a.json_out:
        a.json_out.parent.mkdir(parents=True, exist_ok=True)
        a.json_out.write_text(json.dumps(d, indent=2, default=str), encoding="utf-8")
        print("wrote %s" % a.json_out)

    r, e = d["retail"], d["embedded"]
    say = print
    say("=" * 84)
    say("%s  |  tariff %s  |  system %.0f kWp" % (a.tenant, d["tariff"], d["total_kwp"]))
    say("=" * 84)
    say("site %s kWh, tenant %s kWh (%.1f%% of site)"
        % (kwh(d["site_annual_kwh"]), kwh(r["annual_kwh"]), d["tenant_share_pct"]))
    say("")
    say("NO EMBEDDED NETWORK")
    say("  on-peak  %10s kWh @ %5s c = %10s" % (kwh(r["on_peak_kwh"]), cents(r["on_peak_c"]), money(r["on_peak_aud"])))
    say("  off-peak %10s kWh @ %5s c = %10s" % (kwh(r["off_peak_kwh"]), cents(r["off_peak_c"]), money(r["off_peak_aud"])))
    say("  GreenPower %8s kWh @ %s c = %10s  (%.4fc inc GST)"
        % (kwh(r["annual_kwh"]), cents(r["greenpower_c"], 4), money(r["greenpower_aud"]),
           a.greenpower_c_inc_gst))
    say("  TOTAL %s  = %s c/kWh" % (money(r["total_aud"]), cents(r["unit_c"])))
    say("")
    say("ENPOWERED EMBEDDED NETWORK")
    say("  allocated from grid  %10s kWh (%.0f%%)" % (kwh(e["grid_kwh"]), e["grid_pct"]))
    say("  allocated from solar %10s kWh (%.0f%%)" % (kwh(e["solar_kwh"]), e["solar_pct"]))
    for label, c in e["lines"]:
        say("    %-28s %6s c/kWh" % (label, cents(c)))
    say("    %-28s %6s c/kWh -> %s" % ("Total", cents(e["total_c"]), money(e["import_aud"])))
    say("  solar @ %s c = %s" % (cents(e["solar_c"]), money(e["solar_aud"])))
    say("  import management @ %s c = %s" % (cents(e["mgmt_c"]), money(e["mgmt_aud"])))
    say("  TOTAL %s  = %s c/kWh" % (money(e["total_aud"]), cents(e["unit_c"])))
    say("")
    say("BENEFIT %s/yr" % money(d["benefit_aud"]))
    say("")
    say("wrote %s (%.1f MB)" % (a.out, a.out.stat().st_size / 1e6))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
