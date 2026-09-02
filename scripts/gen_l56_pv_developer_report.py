"""Render the additional-PV sizing and developer economics as one HTML file.

Pure renderer: every figure comes from `results.json` (sizing) and
`developer.json` (economics at a fixed PPA). No external assets, inline SVG and
CSS only, colours from :mod:`wem_solar_bess_optimiser.branding`, no site or
tenant name in this file.

    python scripts/gen_l56_pv_developer_report.py \\
        --results <run>/results.json --developer <run>/developer.json \\
        --out <run>/L56_additional_pv_developer_report.html
"""
from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from wem_solar_bess_optimiser import branding as B  # noqa: E402
from _svg_charts import (  # noqa: E402
    esc, legend, line_chart, money, nice_ticks, num, pct, stacked_chart_n, table,
)

FOCUS_KW = 380.0


def kwh(x, dp=4):
    """A $/kWh rate. Negatives read '-$0.0238', never '$-0.0238'."""
    if x is None:
        return "-"
    return ("-" if x < 0 else "") + "$" + num(abs(x), dp)


def build(res: dict, dev: dict, focus_kw: float, fragment: bool = False,
          artifact_title: str | None = None, alt: dict | None = None,
          alt_res: dict | None = None) -> str:
    m = dev["meta"]
    rmeta = res["meta"]
    ref = dev["reference"]
    incs = dev["increments"]
    summ = dev["summary"]
    ppa = m["ppa_price_per_kwh"]
    hurdle = m["min_equity_irr_pct"]
    labels = ["+%d" % i["delta_kw"] for i in incs]
    focus = next((i for i in incs if i["delta_kw"] == focus_kw), None)

    # ---- tiles -------------------------------------------------------------
    band = [(i, (i["customer"]["inc_breakeven_ppa_per_kwh"]
                 - (i["ppa_floor_for_equity_hurdle_per_kwh"] or 0)))
            for i in incs if i["ppa_floor_for_equity_hurdle_per_kwh"] is not None]
    open_band = [i for i, w in band if w > 0]
    tiles = [
        ("PPA modelled", "%sc/kWh" % num(ppa * 100, 1),
         "escalating %s%%/yr over %d years" % (num(m["ppa_escalation_pct"], 1),
                                               m["ppa_term_years"])),
        ("Developer return at %sc" % num(ppa * 100, 0),
         "%s&ndash;%s%%" % (num(min(i["equity_irr_pct"] for i in incs), 1),
                            num(max(i["equity_irr_pct"] for i in incs), 1)),
         "equity IRR across the sweep &mdash; every size clears the %s%% hurdle"
         % num(hurdle, 0)),
        ("Customer at %sc" % num(ppa * 100, 0), "worse off",
         "incremental solar is worth %s&ndash;%sc/kWh to them; %sc is above that at every size"
         % (num(min(i["customer"]["inc_breakeven_ppa_per_kwh"] for i in incs) * 100, 1),
            num(max(i["customer"]["inc_breakeven_ppa_per_kwh"] for i in incs) * 100, 1),
            num(ppa * 100, 0))),
        ("Sizes where a deal exists",
         "%d of %d" % (len(open_band), len(incs)),
         "only +%d kWp has any price both sides accept" % open_band[0]["delta_kw"]
         if open_band else "no size has a price both sides accept"),
    ]
    tile_html = "".join(
        '<div class=tile><div class=tl>%s</div><div class=tv>%s</div>'
        '<div class=ts>%s</div></div>' % (esc(t), v, s) for t, v, s in tiles)

    # ---- 1. returns --------------------------------------------------------
    eq = [i["equity_irr_pct"] for i in incs]
    dp_ = [i["developer_project_irr_pct"] for i in incs]
    eqn = [i["equity_irr_pct_no_rent"] for i in incs]
    yt, top = nice_ticks(max(eqn) * 1.05)
    ch_irr = line_chart(
        labels,
        [("Equity IRR", eq, "s0"), ("Developer Project IRR", dp_, "s1"),
         ("Equity IRR, no rent", eqn, "s2"),
         ("%s%% equity hurdle" % num(hurdle, 0), [hurdle] * len(incs), "ref")],
        top, yt, "additional kWp", "%", lambda v: num(v, 1), xunit="kWp",
        w=980, h=320, end_labels=False)

    # ---- 2. the viable-price band -----------------------------------------
    floors = [i["ppa_floor_for_equity_hurdle_per_kwh"] for i in incs]
    ceils = [i["customer"]["inc_breakeven_ppa_per_kwh"] for i in incs]
    pyt, ptop = nice_ticks(max(max(floors), max(ceils), ppa) * 1.12)
    ch_band = line_chart(
        labels,
        [("Developer floor (%s%% equity IRR)" % num(hurdle, 0), floors, "s1"),
         ("Customer ceiling (incremental)", ceils, "s0"),
         ("PPA modelled", [ppa] * len(incs), "ref")],
        ptop, pyt, "additional kWp", "$/kWh", lambda v: num(v, 3), xunit="kWp",
        w=980, h=320, end_labels=False)

    # ---- 3. rent decomposition --------------------------------------------
    naive = [i["rent"]["naive_rate_x_delta_aud"] for i in incs]
    dil = [i["rent"]["rate_dilution_aud"] for i in incs]
    act = [i["rent"]["delta_rent_year1_aud"] for i in incs]
    ryt, rtop = nice_ticks(max(naive) * 1.06, 5, min(dil) * 1.15)
    ch_rent = line_chart(
        labels,
        [("Rent on the new kWp at the new rate", naive, "s1"),
         ("Rate dilution on the existing array", dil, "s2"),
         ("Incremental rent actually paid", act, "s0")],
        rtop, ryt, "additional kWp", "$/yr", money, xunit="kWp",
        ymin=ryt[0], w=980, h=330, end_labels=False)

    # ---- 4. absorption -----------------------------------------------------
    absp = [i["rent"]["absorption_pct"] for i in incs]
    rate = [i["rent"]["rate_per_kwp"] for i in incs]
    ayt, atop = nice_ticks(100.0)
    ch_abs = line_chart(
        labels,
        [("Whole-site absorption", absp, "s0"),
         ("65% floor", [m["absorption_floor_pct"]] * len(incs), "ref")],
        atop, ayt, "additional kWp", "% of generation absorbed",
        lambda v: num(v, 1), xunit="kWp", w=470, h=300, end_labels=False)
    r2yt, r2top = nice_ticks(max(rate) * 1.08)
    ch_rate = line_chart(
        labels, [("Licence rate", rate, "s1")], r2top, r2yt,
        "additional kWp", "$/kWp/yr", lambda v: num(v, 2), xunit="kWp",
        w=470, h=300, end_labels=False)

    # ---- 5. year-1 cashflow composition -----------------------------------
    comp = [("Opex", [i["opex_inc_by_year"][0] for i in incs], "s2"),
            ("Asset management", [i["amc_by_year"][0] for i in incs], "s3"),
            ("Rooftop rent", [i["rent_by_year"][0] for i in incs], "s1"),
            ("Debt service", [i["debt_service_cashflows"][1] for i in incs], "s4"),
            ("Retained by equity", [i["equity_cashflows"][1] for i in incs], "s0")]
    rev = [i["ppa_revenue_by_year"][0] for i in incs]
    cyt, ctop = nice_ticks(max(rev) * 1.1)
    ch_comp = stacked_chart_n(labels, comp, ctop, cyt, "additional kWp",
                              "$/yr", xunit="kWp", fmt=money, w=980, h=330,
                              caps=[(v, v) for v in rev])

    # ---- 6. customer -------------------------------------------------------
    cinc = [i["customer"]["inc_net_at_ppa_aud"] for i in incs]
    cws = [i["customer"]["whole_site_net_at_ppa_aud"] for i in incs]
    lo = min(min(cinc), min(cws)) * 1.12
    kyt, ktop = nice_ticks(0.0, 5, lo)
    ch_cust = line_chart(
        labels,
        [("Incremental deal", cinc, "s0"), ("Whole-of-array deal", cws, "s1"),
         ("Break even", [0.0] * len(incs), "ref")],
        max(ktop, 1.0), kyt, "additional kWp",
        "customer net position at %sc ($/yr)" % num(ppa * 100, 0),
        money, xunit="kWp", ymin=kyt[0], w=980, h=310, end_labels=False)

    # ---- 7. whole-of-array customer position ------------------------------
    woa = dev["whole_of_array_customer"]
    wlab = ["existing" if w["delta_kw"] == 0 else "+%d" % w["delta_kw"] for w in woa]
    wbase = woa[0]["baseline_cost_aud"]
    wyt, wtop = nice_ticks(max(w["total_cost_aud"] for w in woa) * 1.06)
    ch_woa = stacked_chart_n(
        wlab,
        [("Grid bill under the system", [w["grid_bill_aud"] for w in woa], "s0"),
         ("PPA payments to the developer", [w["ppa_cost_aud"] for w in woa], "s1")],
        wtop, wyt, "total installed beyond the existing array",
        "$/yr", xunit="kWp", fmt=money, w=980, h=340,
        caps=[(wbase, wbase)] * len(woa))

    t_woa = table(
        ["Size", "No-system bill", "Grid bill", "PPA volume", "PPA cost",
         "Total cost", "Saving", "vs bill", "Breakeven PPA"],
        [[("<b>%s</b>" if w["delta_kw"] == focus_kw else "%s") % (
            "existing only" if w["delta_kw"] == 0 else "+%d kWp" % w["delta_kw"]),
          money(w["baseline_cost_aud"]), money(w["grid_bill_aud"]),
          "%s MWh" % num(w["ppa_volume_kwh"] / 1000, 1), money(w["ppa_cost_aud"]),
          money(w["total_cost_aud"]),
          '<span class="%s">%s</span>' % (
              "good" if w["saving_vs_no_system_aud"] > 0 else "bad",
              money(w["saving_vs_no_system_aud"])),
          pct(w["bill_change_pct"]), kwh(w["breakeven_ppa_per_kwh"])]
         for w in woa],
        caption="Total cost is the grid bill under the system plus PPA payments. "
                "Saving is against having no system at all, so the existing array "
                "and battery are inside the comparison.")

    # ---- 8. grid-bill composition -----------------------------------------
    LBL = {"energy": "Energy", "ircr": "IRCR (capacity)", "network": "Network",
           "renewable_product": "GreenPower", "stc": "STC", "market_fees": "Market fees",
           "ess": "ESS", "lgc": "LGC", "export_revenue": "Export revenue",
           "losses_uplift": "Losses uplift (memo)"}
    gb = (focus or incs[-1])["grid_bill_components"]
    gbref = ref["grid_bill_components"]
    add_keys = [k for k in gb if k != "total" and not gb[k]["is_memo"]]
    memo_keys = [k for k in gb if gb[k].get("is_memo")]
    shown = [k for k in add_keys if abs(gb[k]["baseline_aud"]) > 1.0]

    t_bill = table(
        ["Component", "No-system bill", "Existing system", "+%d kWp" % (focus or incs[-1])["delta_kw"],
         "Change vs no-system", "Change from the expansion", "Expansion c/kWh"],
        [[esc(LBL.get(k, k)), money(gb[k]["baseline_aud"]),
          money(gbref[k]["with_system_aud"]), money(gb[k]["with_system_aud"]),
          money(gb[k]["delta_vs_baseline_aud"]),
          money(gb[k]["delta_vs_reference_aud"]),
          "%s c" % num(gb[k]["marginal_c_per_kwh"], 2)] for k in shown]
        + [["<b>Total bill</b>", "<b>%s</b>" % money(gb["total"]["baseline_aud"]),
            "<b>%s</b>" % money(gbref["total"]["with_system_aud"]),
            "<b>%s</b>" % money(gb["total"]["with_system_aud"]),
            "<b>%s</b>" % money(gb["total"]["delta_vs_baseline_aud"]),
            "<b>%s</b>" % money(gb["total"]["delta_vs_reference_aud"]),
            "<b>%s c</b>" % num(gb["total"]["marginal_c_per_kwh"], 2)]]
        + [['<span class=dim>%s</span>' % esc(LBL.get(k, k)),
            '<span class=dim>%s</span>' % money(gb[k]["baseline_aud"]),
            '<span class=dim>%s</span>' % money(gbref[k]["with_system_aud"]),
            '<span class=dim>%s</span>' % money(gb[k]["with_system_aud"]),
            '<span class=dim>%s</span>' % money(gb[k]["delta_vs_baseline_aud"]),
            '<span class=dim>%s</span>' % money(gb[k]["delta_vs_reference_aud"]),
            '<span class=dim>&mdash;</span>'] for k in memo_keys],
        caption="The bill is the cost stack priced twice: once on the raw load, once on "
                "the residual import after dispatch. Components above the total are "
                "additive; the losses uplift is a memo line, already re-split into the "
                "volumetric components.")

    # Marginal saving by component, per increment.
    top_keys = ["energy", "network", "ircr"]
    other = [k for k in add_keys if k not in top_keys]
    mseries = ([(LBL[k], [-i["grid_bill_components"][k]["delta_vs_reference_aud"]
                          for i in incs], "s%d" % j) for j, k in enumerate(top_keys)]
               + [("Everything else",
                   [-sum(i["grid_bill_components"][k]["delta_vs_reference_aud"]
                         for k in other) for i in incs], "s3")])
    gyt, gtop = nice_ticks(max(sum(sr[1][i] for sr in mseries)
                               for i in range(len(incs))) * 1.08)
    ch_bill = stacked_chart_n(labels, mseries, gtop, gyt, "additional kWp",
                              "$/yr saved by the expansion", xunit="kWp",
                              fmt=money, w=980, h=340)

    # ---- 9. grid import cost assumptions -----------------------------------
    A = m["grid_cost_assumptions"]
    ircr_a = A["ircr"]
    ircr_mw = [c["ircr_capacity_mw"] for c in res["cells"] if c["delta_kw"] > 0]
    iyt, itop = nice_ticks(max(ircr_mw) * 1.08)
    ch_ircr = line_chart(
        labels, [("Chargeable capacity", ircr_mw, "s2")], itop, iyt,
        "additional kWp", "chargeable MW", lambda v: num(v, 4), xunit="kWp",
        w=470, h=290, end_labels=False)

    t_assume = table(
        ["Charge", "Basis", "Rate (FY%s)" % A["fy_end"], "Escalation"],
        [["Energy",
          esc(A["energy"]["mode"]) + ", " + esc(", ".join(
              "%s %s-%s %s" % (w["name"], w["start"], w["end"], w["days"])
              for w in A["energy"]["tou_windows"])),
          "$%s/MWh" % num(A["energy"]["tou_windows"][0]["rate_per_mwh"], 2)
          if A["energy"]["tou_windows"]
          else "$%s/MWh" % num(A["energy"]["flat_per_mwh"], 2),
          pct(A["energy"]["escalation_pct"])],
         ["Network",
          "auto-selected Western Power tariff on the residual import "
          "(fixed + demand + volumetric)",
          esc(rmeta["baseline_tariff"]) + ", vendored list", "per published list"],
         ["IRCR (capacity)", esc(ircr_a["formula"]),
          "RCP $%s/MW/yr &middot; TDL %s &middot; total %s &middot; SRCC %s"
          % (num(ircr_a["rcp_per_mw_year"], 0), num(ircr_a["tdl_ratio"], 4),
             num(ircr_a["total_ratio"], 4), pct(ircr_a["srcc_pct"])), pct(2.5)],
         ["ESS", "volumetric on import", "$%s/MWh" % num(A["ess"]["per_mwh"], 2),
          pct(A["ess"]["escalation_pct"])],
         ["Market fees", "volumetric on import",
          "$%s/MWh" % num(A["market_fees"]["per_mwh"], 2),
          pct(A["market_fees"]["escalation_pct"])],
         ["LGC", "RPP %s of import, at spot" % pct(A["lgc"]["rpp_pct"]),
          "$%s/certificate" % num(A["lgc"]["spot_per_certificate"], 2), "flat"],
         ["STC", "STP %s of import, at spot, phasing out %d"
          % (pct(A["stc"]["stp_pct"]), A["stc"]["phaseout_year"]),
          "$%s/certificate" % num(A["stc"]["spot_per_certificate"], 2), "flat"],
         ["GreenPower", esc(A["renewable_product"]["mode"]),
          "$%s/MWh" % num(A["renewable_product"]["premium_per_mwh"], 2), "flat"],
         ["Losses (DLF&times;TLF)",
          "uplift on the volumetric components, then re-split into them",
          "%s &times; %s = %s" % (num(A["losses"]["dlf"], 4),
                                  num(A["losses"]["tlf"], 4),
                                  num(A["losses"]["combined"], 4)), "flat"],
         ["Export", "surplus earns nothing",
          "$%s/MWh" % num(A["export"]["feed_in_per_mwh"], 2), "flat"],
         ["Import multiplier", "global scalar on the import stack",
          num(A["grid_import_cost_multiplier"], 3), "&mdash;"]],
        caption="Every input that prices a kilowatt-hour of grid import, resolved to "
                "FY%s. Escalation applies to later project years." % A["fy_end"])

    # ---- 10. alternative tariff -------------------------------------------
    alt_html = ""
    if alt is not None:
        am, aw = alt["meta"], alt["whole_of_array_customer"]
        atar = (alt_res or {}).get("meta", {}).get("baseline_tariff", "alternative")
        awlab = ["existing" if w["delta_kw"] == 0 else "+%d" % w["delta_kw"] for w in aw]
        abase = aw[0]["baseline_cost_aud"]
        ayt, atop2 = nice_ticks(max(max(w["total_cost_aud"] for w in aw),
                                    max(w["baseline_cost_aud"] for w in aw)) * 1.06)
        ch_alt = stacked_chart_n(
            awlab,
            [("Grid bill under the system", [w["grid_bill_aud"] for w in aw], "s0"),
             ("PPA payments to the developer", [w["ppa_cost_aud"] for w in aw], "s1")],
            atop2, ayt, "total installed beyond the existing array", "$/yr",
            xunit="kWp", fmt=money, w=980, h=340, caps=[(abase, abase)] * len(aw))

        t_alt = table(
            ["Size", "No-system bill", "Grid bill", "PPA cost", "Total cost",
             "Saving", "vs bill", "Breakeven PPA",
             "Saving under %s" % esc(rmeta["baseline_tariff"])],
            [[("<b>%s</b>" if w["delta_kw"] == focus_kw else "%s") % (
                "existing only" if w["delta_kw"] == 0 else "+%d kWp" % w["delta_kw"]),
              money(w["baseline_cost_aud"]), money(w["grid_bill_aud"]),
              money(w["ppa_cost_aud"]), money(w["total_cost_aud"]),
              '<span class="%s">%s</span>' % (
                  "good" if w["saving_vs_no_system_aud"] > 0 else "bad",
                  money(w["saving_vs_no_system_aud"])),
              pct(w["bill_change_pct"]), kwh(w["breakeven_ppa_per_kwh"]),
              '<span class=dim>%s</span>' % money(b["saving_vs_no_system_aud"])]
             for w, b in zip(aw, woa)],
            caption="Same system, same PPA, priced on %s throughout. The last column "
                    "repeats the %s result for comparison."
                    % (esc(atar), esc(rmeta["baseline_tariff"])))

        a0, b0 = aw[0], woa[0]
        alt_html = """
<h2>Alternative: the customer priced on %s</h2>
<p>Everything above prices the site on <b>%s</b>, which the model selects as the cheapest
eligible tariff. This section reprices the identical system and the identical %sc/kWh PPA
on <b>%s</b> instead &mdash; baseline and with-system alike, so the comparison is clean.</p>
<div class=card>%s%s</div>
%s
<div class=note><b>%s</b> On %s the no-system bill is %s against %s on %s &mdash;
%s more. Because the PPA price is unchanged while the avoided cost is %s, the customer's
whole-of-array position moves from %s to <b>%s</b> at the existing array, and the
whole-of-array breakeven moves from %s to <b>%s</b>/kWh.</div>""" % (
            esc(atar), esc(rmeta["baseline_tariff"]), num(ppa * 100, 0), esc(atar),
            legend([("Grid bill", "s0"), ("PPA payments", "s1"),
                    ("No-system bill", "ref")]), ch_alt, t_alt,
            ("A more expensive tariff makes the deal work better."
             if a0["saving_vs_no_system_aud"] > b0["saving_vs_no_system_aud"]
             else "A more expensive tariff does not rescue the deal."),
            esc(atar), money(a0["baseline_cost_aud"]), money(b0["baseline_cost_aud"]),
            esc(rmeta["baseline_tariff"]),
            money(a0["baseline_cost_aud"] - b0["baseline_cost_aud"]),
            ("higher" if a0["breakeven_ppa_per_kwh"] > b0["breakeven_ppa_per_kwh"]
             else "lower"),
            money(b0["saving_vs_no_system_aud"]), money(a0["saving_vs_no_system_aud"]),
            kwh(b0["breakeven_ppa_per_kwh"]), kwh(a0["breakeven_ppa_per_kwh"]))

    # ---- tables ------------------------------------------------------------
    t_econ = table(
        ["Added kWp", "Capex", "Equity", "Yr-1 PPA rev", "Yr-1 rent",
         "Dev IRR", "Equity IRR", "Equity payback", "NPV @10.5%"],
        [[("<b>+%d</b>" if i["delta_kw"] == focus_kw else "+%d") % i["delta_kw"],
          money(i["capex_inc_aud"]), money(i["equity_aud"]),
          money(i["ppa_revenue_by_year"][0]), money(i["rent_by_year"][0]),
          pct(i["developer_project_irr_pct"]), "<b>%s</b>" % pct(i["equity_irr_pct"]),
          "&mdash;" if i["equity_payback_years"] is None else num(i["equity_payback_years"], 1),
          money(i["equity_npv_aud"])] for i in incs],
        caption="At %sc/kWh escalating %s%%/yr. Capex is incremental only &mdash; the "
                "existing array is sunk." % (num(ppa * 100, 0), num(m["ppa_escalation_pct"], 1)))

    t_rent = table(
        ["Added kWp", "Absorption", "Rate $/kWp", "Whole-site rent", "Rent as it stands",
         "Incremental rent", "Naive rate&times;&Delta;", "Rate dilution", "Dilution share"],
        [[("<b>+%d</b>" if i["delta_kw"] == focus_kw else "+%d") % i["delta_kw"],
          pct(i["rent"]["absorption_pct"]), num(i["rent"]["rate_per_kwp"], 2),
          money(i["rent"]["rent_whole_site_year1_aud"]),
          money(i["rent"]["rent_reference_year1_aud"]),
          "<b>%s</b>" % money(i["rent"]["delta_rent_year1_aud"]),
          money(i["rent"]["naive_rate_x_delta_aud"]),
          money(i["rent"]["rate_dilution_aud"]),
          pct(i["rent"]["dilution_share_of_naive_pct"], 0)] for i in incs],
        caption="Incremental rent is the difference of two whole-site rents. The naive "
                "column is what rate&times;&Delta;kWp would have charged; the dilution "
                "column is the rent given back on the existing %d kWp as the rate falls."
                % ref["total_kwp"])

    t_cust = table(
        ["Added kWp", "&Delta; bill saving", "&Delta; renewable", "Incremental breakeven",
         "Headroom vs %sc" % num(ppa * 100, 0), "Customer net", "Whole-site breakeven",
         "Whole-site net", "Verdict"],
        [[("<b>+%d</b>" if i["delta_kw"] == focus_kw else "+%d") % i["delta_kw"],
          money(i["customer"]["inc_savings_year1_aud"]),
          "%s MWh" % num(i["customer"]["inc_renewable_kwh_year1"] / 1000, 1),
          kwh(i["customer"]["inc_breakeven_ppa_per_kwh"]),
          '<span class="%s">%s c</span>' % (
              "good" if i["customer"]["inc_headroom_c_per_kwh"] >= 0 else "bad",
              num(i["customer"]["inc_headroom_c_per_kwh"], 2)),
          money(i["customer"]["inc_net_at_ppa_aud"]),
          kwh(i["customer"]["whole_site_breakeven_ppa_per_kwh"]),
          money(i["customer"]["whole_site_net_at_ppa_aud"]),
          '<span class="%s">%s</span>' % (
              "good" if i["customer"]["inc_passes"] else "bad",
              "accepts" if i["customer"]["inc_passes"] else "declines")]
         for i in incs],
        caption="Two tests. Incremental: is the added solar worth %sc to the customer? "
                "Whole-of-array: does the blended deal still save them money?"
                % num(ppa * 100, 0))

    t_band = table(
        ["Added kWp", "Developer floor", "Customer ceiling", "Band width", "Deal?"],
        [[("<b>+%d</b>" if i["delta_kw"] == focus_kw else "+%d") % i["delta_kw"],
          "&mdash;" if i["ppa_floor_for_equity_hurdle_per_kwh"] is None
          else kwh(i["ppa_floor_for_equity_hurdle_per_kwh"]),
          kwh(i["customer"]["inc_breakeven_ppa_per_kwh"]),
          "&mdash;" if i["ppa_floor_for_equity_hurdle_per_kwh"] is None else
          '<span class="%s">%s</span>' % (
              "good" if i["customer"]["inc_breakeven_ppa_per_kwh"]
              > i["ppa_floor_for_equity_hurdle_per_kwh"] else "bad",
              kwh(i["customer"]["inc_breakeven_ppa_per_kwh"]
                  - i["ppa_floor_for_equity_hurdle_per_kwh"])),
          '<span class="%s">%s</span>' % (
              "good" if (i["ppa_floor_for_equity_hurdle_per_kwh"] is not None
                         and i["customer"]["inc_breakeven_ppa_per_kwh"]
                         > i["ppa_floor_for_equity_hurdle_per_kwh"]) else "bad",
              "band exists" if (i["ppa_floor_for_equity_hurdle_per_kwh"] is not None
                                and i["customer"]["inc_breakeven_ppa_per_kwh"]
                                > i["ppa_floor_for_equity_hurdle_per_kwh"])
              else "no price closes")] for i in incs],
        caption="The lowest price the developer can accept against the highest the "
                "customer can justify, on an incremental basis.")

    scale_rows = sorted(((float(k), v) for k, v in m["rental_scale"].items()))
    t_scale = table(["Absorption %", "$/kWp/yr"],
                    [[num(k, 0), num(v, 1)] for k, v in scale_rows],
                    caption="Client-supplied licence scale, indexed at %s%%/yr. "
                            "Replaces the shipped default."
                            % num(m["rooftop_rental_escalation_pct"], 1))

    # ---- +380 focus --------------------------------------------------------
    focus_html = ""
    if focus:
        f, fc, fr = focus, focus["customer"], focus["rent"]
        ftiles = [
            ("Capex", money(f["capex_inc_aud"]), "%d kWp at $1,180/kWp" % f["delta_kw"]),
            ("Equity IRR", pct(f["equity_irr_pct"]),
             "Developer Project IRR %s &middot; equity %s" % (
                 pct(f["developer_project_irr_pct"]), money(f["equity_aud"]))),
            ("Yr-1 PPA revenue", money(f["ppa_revenue_by_year"][0]),
             "%s MWh of added renewable at %sc"
             % (num(f["renewable_kwh_inc_year1"] / 1000, 1), num(ppa * 100, 0))),
            ("Yr-1 rooftop rent", money(f["rent_by_year"][0]),
             "%s%% absorption &rarr; $%s/kWp/yr on %d kWp total"
             % (num(fr["absorption_pct"], 1), num(fr["rate_per_kwp"], 2), fr["total_kwp"])),
        ]
        ftile_html = "".join(
            '<div class=tile><div class=tl>%s</div><div class=tv>%s</div>'
            '<div class=ts>%s</div></div>' % (esc(t), v, s) for t, v, s in ftiles)
        rows = []
        for y in range(m["ppa_term_years"]):
            rows.append([str(y + 1), money(f["ppa_revenue_by_year"][y]),
                         money(f["opex_inc_by_year"][y]), money(f["amc_by_year"][y]),
                         money(f["rent_by_year"][y]),
                         money(f["investor_cashflows"][y + 1]),
                         money(f["debt_service_cashflows"][y + 1]),
                         money(f["equity_cashflows"][y + 1])])
        t_focus = table(["Year", "PPA revenue", "Opex", "Asset mgmt", "Rooftop rent",
                         "Project CF", "Debt service", "Equity CF"], rows,
                        caption="Incremental cashflow for the +%d kWp case. Year 0 is "
                                "%s capex plus %s development fee, %s of it debt-funded."
                                % (f["delta_kw"], money(f["capex_inc_aud"]),
                                   money(f["dev_fee_aud"]), money(f["debt_aud"])))
        focus_html = """
<h2>The +%d kWp case</h2>
<p>The size you asked to see costed specifically. It sits at <b>%s%% whole-site
absorption</b> &mdash; comfortably above the %s%% floor, so the licence rate is not
clamped &mdash; and adds <b>%s MWh</b> of renewable delivered to load in year one.</p>
<div class=tiles>%s</div>
<div class=note>At %sc/kWh the developer earns <b>%s equity IRR</b> on %s of capex.
The customer, though, values that added solar at <b>%s/kWh</b>: they would be
<b>%s/yr worse off</b> in year one. The lowest price the developer can accept here is
%s/kWh, which is %sc <i>above</i> the customer's ceiling &mdash; so at this size no
price satisfies both parties.</div>
<div class=card>%s</div>""" % (
            f["delta_kw"], num(fr["absorption_pct"], 1), num(m["absorption_floor_pct"], 0),
            num(f["renewable_kwh_inc_year1"] / 1000, 1), ftile_html,
            num(ppa * 100, 0), pct(f["equity_irr_pct"]), money(f["capex_inc_aud"]),
            kwh(fc["inc_breakeven_ppa_per_kwh"]),
            money(abs(fc["inc_net_at_ppa_aud"])),
            kwh(f["ppa_floor_for_equity_hurdle_per_kwh"]),
            num((f["ppa_floor_for_equity_hurdle_per_kwh"]
                 - fc["inc_breakeven_ppa_per_kwh"]) * 100, 2),
            t_focus)

    # ---- CSS / JS ----------------------------------------------------------
    L, D_ = B.CHART_SERIES, B.CHART_SERIES_DARK
    dark = ("--bg:#0B1120;--surface:#111A2C;--ink:#E2E8F0;--muted:#94A3B8;"
            "--line:#26334D;--brand:#2DD4BF;--brand-strong:#134E4A;--brand-bg:#0C2B29;"
            "--good:#34D399;--bad:#F87171;--warn:#FBBF24;--warn-bg:#33240A;"
            + "".join("--s%d:%s;" % (i, D_[i]) for i in range(6)) + "color-scheme:dark;")
    css = """
:root{--bg:%s;--surface:%s;--ink:%s;--muted:%s;--line:%s;--brand:%s;--brand-strong:%s;
 --brand-bg:%s;--good:%s;--bad:%s;--warn:%s;--warn-bg:%s;%scolor-scheme:light;}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]){%s}}
:root[data-theme=dark]{%s}
*{box-sizing:border-box}
body{margin:0;background:var(--bg);color:var(--ink);
 font:15px/1.6 -apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif}
.wrap{max-width:1080px;margin:0 auto;padding:0 24px 72px}
header{background:linear-gradient(135deg,var(--brand) 0%%,var(--brand-strong) 100%%);
 color:#fff;padding:40px 24px 34px;margin-bottom:32px}
header .inner{max-width:1080px;margin:0 auto}
header h1{margin:0 0 6px;font-size:27px;letter-spacing:-.2px}
header .sub{opacity:.9;font-size:14px}
h2{font-size:19px;margin:40px 0 6px;padding-bottom:7px;border-bottom:2px solid var(--line)}
h3{font-size:15.5px;margin:26px 0 4px}
h4{font-size:13.5px;margin:0 0 6px;color:var(--muted);font-weight:600}
p{margin:9px 0}.lead{color:var(--muted)}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(215px,1fr));gap:14px;margin:22px 0 8px}
.tile{background:var(--surface);border:1px solid var(--line);border-left:3px solid var(--s0);
 border-radius:9px;padding:14px 16px}
.tl{font-size:11.5px;text-transform:uppercase;letter-spacing:.55px;color:var(--muted)}
.tv{font-size:25px;font-weight:650;margin:3px 0;letter-spacing:-.5px}
.ts{font-size:12.5px;color:var(--muted);line-height:1.45}
.card{background:var(--surface);border:1px solid var(--line);border-radius:10px;padding:18px 20px;margin:16px 0}
.chart{width:100%%;height:auto;display:block;overflow:visible}
.grid{stroke:var(--line);stroke-width:1}.axis{stroke:var(--line);stroke-width:1.5}
.tick{fill:var(--muted);font-size:11px}.axlabel{fill:var(--muted);font-size:11.5px;font-weight:600}
.dlab{fill:var(--ink);font-size:11.5px;font-weight:650}
.cap{stroke:var(--ink);stroke-width:1.4;opacity:.55}
%s
path.ln{fill:none;stroke-width:2;stroke-linejoin:round;stroke-linecap:round}
path.ln.ref{stroke:var(--muted);stroke-width:1.4;stroke-dasharray:5 4}
circle.pt{stroke:var(--surface);stroke-width:2}
.mk{cursor:pointer}.mk:hover rect{opacity:.82}
.mk:focus{outline:2px solid var(--brand);outline-offset:2px}
.legend{display:flex;gap:18px;flex-wrap:wrap;margin:2px 0 10px;font-size:12.5px;color:var(--muted)}
.lg{display:inline-flex;align-items:center;gap:7px}
.lg i{width:11px;height:11px;border-radius:3px;display:inline-block}
.lg i.ref{background:var(--muted)}
.tw{overflow-x:auto;margin:12px 0}
table{border-collapse:collapse;width:100%%;font-size:13.2px;min-width:560px}
caption{caption-side:top;text-align:left;color:var(--muted);font-size:12.5px;padding-bottom:7px}
th,td{padding:8px 11px;border-bottom:1px solid var(--line);text-align:left;white-space:nowrap}
th{background:var(--brand-bg);color:var(--brand-strong);font-size:11.5px;
 text-transform:uppercase;letter-spacing:.4px}
:root[data-theme=dark] th{color:var(--brand)}
@media (prefers-color-scheme:dark){:root:not([data-theme=light]) th{color:var(--brand)}}
td.r,th.r{text-align:right;font-variant-numeric:tabular-nums}
tbody tr:hover{background:var(--brand-bg)}
.good{color:var(--good);font-weight:650}.bad{color:var(--bad);font-weight:650}
.row{display:flex;gap:22px;flex-wrap:wrap}.half{flex:1 1 380px;min-width:320px}
.note{background:var(--warn-bg);border-left:3px solid var(--warn);padding:12px 15px;
 border-radius:0 8px 8px 0;margin:14px 0;font-size:13.4px}
.note b{color:var(--warn)}
ul{margin:8px 0;padding-left:20px}li{margin:4px 0}
#tt{position:fixed;pointer-events:none;opacity:0;transition:opacity .1s;
 background:var(--ink);color:var(--bg);padding:7px 10px;border-radius:6px;
 font-size:12.2px;white-space:pre;z-index:9;box-shadow:0 4px 14px rgba(0,0,0,.22)}
footer{color:var(--muted);font-size:12.3px;border-top:1px solid var(--line);
 margin-top:44px;padding-top:16px}
@media print{header{background:var(--brand)}.card,.chart{break-inside:avoid}}
""" % (B.BG, B.SURFACE, B.INK, B.MUTED, B.LINE, B.BRAND, B.BRAND_STRONG, B.BRAND_BG,
       B.GOOD, B.BAD, B.WARN, B.WARN_BG,
       "".join("--s%d:%s;" % (i, L[i]) for i in range(6)), dark, dark,
       "\n".join("rect.s%d,circle.s%d,.lg i.s%d{fill:var(--s%d);background:var(--s%d)}\n"
                 "path.ln.s%d{stroke:var(--s%d)}" % (i, i, i, i, i, i, i)
                 for i in range(6)))

    js = """
(function(){var tt=document.getElementById('tt');
 function show(e,t){tt.textContent=t;tt.style.opacity=1;move(e);}
 function move(e){var x=(e.clientX||0)+14,y=(e.clientY||0)+14;var r=tt.getBoundingClientRect();
  if(x+r.width>innerWidth-8)x=innerWidth-r.width-8;
  if(y+r.height>innerHeight-8)y=(e.clientY||0)-r.height-12;
  tt.style.left=x+'px';tt.style.top=y+'px';}
 function hide(){tt.style.opacity=0;}
 document.querySelectorAll('.mk').forEach(function(g){var t=g.getAttribute('data-t');
  g.addEventListener('mouseenter',function(e){show(e,t);});
  g.addEventListener('mousemove',move);g.addEventListener('mouseleave',hide);
  g.addEventListener('focus',function(){var b=g.getBoundingClientRect();
   show({clientX:b.left+b.width/2,clientY:b.top},t);});
  g.addEventListener('blur',hide);});})();
"""

    best = open_band[0] if open_band else None
    body = """<div id=tt></div>
<header><div class=inner>
<h1>Additional rooftop PV &mdash; sizing and developer economics</h1>
<div class=sub>%s kWp PV + %s kWh BESS already installed and sunk &middot;
%sc/kWh PPA escalating %s%%/yr &middot; %d-year term &middot; %s MWh/yr site load</div>
</div></header>
<div class=wrap>

<p class=lead>How much more PV is worth building on a roof that already carries
%s kWp, and what the developer earns at %sc/kWh after paying the landowner a
rooftop licence. The existing array and battery were funded by the same developer,
so their cost is sunk: every figure here is incremental.</p>

<div class=tiles>%s</div>

<div class=note><b>The short answer.</b> At %sc/kWh the developer does well at every
size &mdash; equity IRR from %s down to %s, all above the %s%% hurdle. But the customer
does not: additional solar displaces only %s&ndash;%sc/kWh of their grid cost, so %sc is
above what it is worth to them at <i>every</i> size tested. %s</div>

<h2>What the developer earns</h2>
<p>Returns fall steadily with size because each extra panel is absorbed less well
than the last. Nothing in the range breaches the hurdle, so on the developer's side
alone the answer would be "build the largest increment that fits".</p>
<div class=card>%s%s</div>

<h2>Whether a deal exists at all</h2>
<p>The developer cannot go below the price that returns %s%%; the customer cannot go
above what the energy saves them. Where the floor sits above the ceiling there is no
price either party can move to &mdash; the gap has to be closed by structure, not by
negotiation.</p>
<div class=card>%s%s</div>
%s

<h2>The rooftop licence, and why it does not scale with size</h2>
<p>The rate is set by whole-site absorption and applied to the whole array, so adding
panels both adds rent and removes it: absorption falls, the rate falls, and the rent on
the existing %s kWp falls with it. The dilution gives back roughly %s%% of what the new
panels would otherwise cost in rent.</p>
<div class=card>%s%s</div>
%s

<h2>Absorption and the licence rate</h2>
<p>Absorption here counts solar that charges the battery and is discharged against load
later &mdash; it is generation minus what is exported or curtailed. The %s%% floor is
never reached: the sweep spans %s%% down to %s%%.</p>
<div class=card><div class=row>
<div class=half><h4>Whole-site absorption</h4>%s</div>
<div class=half><h4>Licence rate</h4>%s</div>
</div>%s</div>

<h2>Where the year-1 revenue goes</h2>
<p>Stacked against the whisker, which marks PPA revenue. Rent is the largest single
outgoing at every size except the smallest.</p>
<div class=card>%s%s</div>

<h2>The customer's position</h2>
<p>Two readings. On an <b>incremental</b> deal the customer pays %sc for energy worth
about %sc to them, and declines. On a <b>whole-of-array</b> deal the blended price is
compared against everything the system delivers &mdash; but even that is marginally
negative here, because %sc/kWh is fractionally above the site's current whole-site
breakeven of %s/kWh.</p>
<div class=card>%s%s</div>
%s

<h2>How the grid bill is built, and what changes</h2>
<p>The bill is the WEM cost stack priced twice each year: once on the raw load, giving
the no-system baseline, and once on the residual grid import left after solar and battery
dispatch. The difference is the saving. Tariff is %s on the FY%s price list.</p>
%s
<div class=note><b>The existing system has already banked the expensive half of the
saving.</b> Of the %s it saves against a no-system bill, <b>%s%% is IRCR</b> and
<b>%s%% is energy</b> &mdash; the battery discharges into the hot-season weekday 17&ndash;19h
window that sets the IRCR charge, and that charge can only be avoided once. Expanding
the array adds just %s more of IRCR saving, because the extra generation lands at midday,
not in the evening window.</div>
<p>So the expansion saves mostly <b>energy</b> at %s c/kWh, plus %s c of network and
%s c of IRCR &mdash; <b>%s c/kWh in total</b>. That figure is the customer's incremental
ceiling, derived here from the cost stack and matching the breakeven in the table above
to four decimal places.</p>
<div class=card>%s%s</div>

<h2>What drives the IRCR charge</h2>
<p>IRCR is a <b>capacity</b> charge, not an energy one. It is levied on a chargeable MW
figure taken from the site's demand in a narrow window &mdash; %s &mdash; and priced at
the reserve capacity price:</p>
<div class=card><p><code>%s</code></p>
<ul>
<li>The <b>top %d in-window intervals</b> are taken and their <b>median</b> MW used, so
one unlucky half hour cannot set the charge, but a consistently high evening does.</li>
<li><b>TDL %s</b> and <b>total ratio %s</b> gross the site figure up to a
system-coincident basis; <b>SRCC %s</b> adds the shared reserve component.</li>
<li><b>RCP $%s/MW/yr</b> is the price. Here the chargeable figure falls from %s MW to
%s MW across the whole sweep &mdash; %s of saving for 500 kWp of panels.</li>
</ul>
<div class=row><div class=half><h4>Chargeable capacity by size</h4>%s</div>
<div class=half><h4>Why extra panels barely move it</h4>
<p class=lead>The window is %s. Solar output there is low or zero, so extra generation
cannot reach the intervals that set the charge. The battery already can &mdash; it
discharges into that window &mdash; which is why the existing system captures %s of the
IRCR saving while the expansion adds only %s.</p></div></div></div>
<div class=note><b>A caveat worth knowing, because IRCR is %s%% of the value.</b> The cost
stack is configured with <code>mode: %s</code>, but the code path always uses the
<b>window proxy</b> instead &mdash; there is no AEMO peak-interval fetch. So the charge is
computed from <i>this site's own</i> top %d evening peaks rather than AEMO's published
system peak intervals, which is what the real rule uses. A battery shaves your own peaks
reliably; it cannot perfectly anticipate the system's. The IRCR saving modelled here is
therefore likely <b>optimistic</b>, and with it the customer's baseline saving and the
whole-of-array breakeven.</div>

<h2>Grid import cost assumptions</h2>
<p>Everything that prices a kilowatt-hour of import, resolved to FY%s. Network comes from
the vendored Western Power price list rather than a rate typed here, and the load window
sits entirely inside the two vendored lists, so no year-1 price is synthesised.</p>
%s

<h2>The customer including the existing array and battery</h2>
<p>The test above prices the increment on its own. This one prices the whole
installation the way a customer signs for it: the grid bill they still pay, plus PPA
payments on everything the system delivers, against the bill they would face with no
system at all. The existing %s kWp and %s kWh are inside this comparison.</p>
<div class=card>%s%s</div>
%s
<div class=note><b>At %sc/kWh the existing system already returns nothing.</b> With the
array exactly as it stands today the customer pays %s against a no-system bill of
%s &mdash; they are %s/yr <i>worse off</i>, before any expansion. The whole-of-array
breakeven is %s/kWh, so %sc sits just above it, and every increment pushes it further:
%s/yr at +%d kWp, a %s increase on the bill.</div>
<p>The reason is that the PPA bills on <b>everything</b> the system delivers, including
energy time-shifted through the battery, while the avoided grid cost per delivered kWh is
only %s. Round-trip losses are already borne by the developer &mdash; a kWh of solar
charged into the battery bills as the ~0.92 kWh that comes back out &mdash; and only
%s%% of the billed volume comes from a grid-charged battery rather than PV, so neither of
those explains the gap. The price simply exceeds the value.</p>
<div class=note>For the customer to see a <b>%s%% bill saving</b> on the whole array as it
stands, the PPA would need to be about <b>%s/kWh</b>. That is below the %s/kWh the
developer needs on the smallest increment to clear its %s%% equity hurdle &mdash; so the
gap is structural at this site, not a matter of splitting the difference.</div>

%s
<h2>Assumptions</h2>
<div class=card>%s</div>
<div class=note>
<ul>
<li><b>Sunk plant.</b> The existing %s kWp and %s kWh cost nothing in this analysis.
The one channel through which they still matter is the rent: the licence rate is struck
on whole-site absorption, so the increment changes what is paid on the existing array.</li>
<li><b>Absorption</b> is generation less export and curtailment, so battery-routed solar
counts. The engine's own self-consumption figure excludes battery charging and reads
%s points lower at the reference; using it would have overstated the licence rate.</li>
<li><b>Export.</b> Feed-in is $0/MWh in every vendored year, so exported and curtailed
energy are worth the same &mdash; nothing. The split between them is not economically
meaningful and is reported combined.</li>
<li><b>No new battery.</b> The existing battery's year-10 replacement is identical in
every case and cancels out of the increment.</li>
<li><b>Prices</b> come from the vendored FY2025-26 and FY2026-27 lists; the load window
sits entirely inside them, so no year-1 price is synthesised.</li>
</ul></div>

<footer>Generated %s from %s &middot; sizing on %s MWh/yr, %s kW peak &middot;
tariff %s &middot; %d increments evaluated.</footer>
</div>""" % (
        num(rmeta["existing_kwp"], 0), num(rmeta["existing_bess_kwh"], 0),
        num(ppa * 100, 0), num(m["ppa_escalation_pct"], 1), m["ppa_term_years"],
        num(rmeta["annual_mwh"], 0),
        num(rmeta["existing_kwp"], 0), num(ppa * 100, 0),
        tile_html,
        num(ppa * 100, 0), pct(max(eq)), pct(min(eq)), num(hurdle, 0),
        num(min(ceils) * 100, 1), num(max(ceils) * 100, 1), num(ppa * 100, 0),
        ("Only the +%d kWp step has any price both sides could sign, and that window is "
         "%sc/kWh wide." % (best["delta_kw"],
                            num((best["customer"]["inc_breakeven_ppa_per_kwh"]
                                 - best["ppa_floor_for_equity_hurdle_per_kwh"]) * 100, 2))
         if best else "No size tested has a price both sides could sign."),
        legend([("Equity IRR", "s0"), ("Developer Project IRR", "s1"),
                ("Equity IRR, no rent", "s2"), ("Hurdle", "ref")]), ch_irr,
        num(hurdle, 0),
        legend([("Developer floor", "s1"), ("Customer ceiling", "s0"),
                ("PPA modelled", "ref")]), ch_band, t_band,
        num(ref["total_kwp"], 0),
        num(sum(abs(i["rent"]["rate_dilution_aud"]) for i in incs)
            / sum(i["rent"]["naive_rate_x_delta_aud"] for i in incs) * 100, 0),
        legend([("Rent on new kWp", "s1"), ("Rate dilution", "s2"),
                ("Incremental rent", "s0")]), ch_rent, t_rent,
        num(m["absorption_floor_pct"], 0), num(max(absp), 1), num(min(absp), 1),
        ch_abs, ch_rate,
        legend([("Absorption", "s0"), ("65% floor", "ref")]),
        legend([("Opex", "s2"), ("Asset management", "s3"), ("Rooftop rent", "s1"),
                ("Debt service", "s4"), ("Retained by equity", "s0")]), ch_comp,
        num(ppa * 100, 0), num(sum(ceils) / len(ceils) * 100, 0), num(ppa * 100, 0),
        kwh(ref["savings_year1_aud"] / ref["renewable_kwh_year1"]),
        legend([("Incremental deal", "s0"), ("Whole-of-array deal", "s1"),
                ("Break even", "ref")]), ch_cust, t_cust,
        esc(rmeta["baseline_tariff"]), esc(str(rmeta["fy_end"])), t_bill,
        money(gbref["total"]["baseline_aud"] - gbref["total"]["with_system_aud"]),
        num(ref["component_share_of_saving_pct"]["ircr"], 0),
        num(ref["component_share_of_saving_pct"]["energy"], 0),
        money(-gb["ircr"]["delta_vs_reference_aud"]),
        num(gb["energy"]["marginal_c_per_kwh"], 2),
        num(gb["network"]["marginal_c_per_kwh"], 2),
        num(gb["ircr"]["marginal_c_per_kwh"], 2),
        num(gb["total"]["marginal_c_per_kwh"], 2),
        legend([("Energy", "s0"), ("Network", "s1"), ("IRCR", "s2"),
                ("Everything else", "s3")]), ch_bill,
        esc(ircr_a["window"]), esc(ircr_a["formula"]), ircr_a["top_n"],
        num(ircr_a["tdl_ratio"], 4), num(ircr_a["total_ratio"], 4),
        pct(ircr_a["srcc_pct"]), num(ircr_a["rcp_per_mw_year"], 0),
        num(max(ircr_mw), 4), num(min(ircr_mw), 4),
        money(-incs[-1]["grid_bill_components"]["ircr"]["delta_vs_reference_aud"]),
        ch_ircr, esc(ircr_a["window"]),
        money(gbref["ircr"]["baseline_aud"] - gbref["ircr"]["with_system_aud"]),
        money(-gb["ircr"]["delta_vs_reference_aud"]),
        num(ref["component_share_of_saving_pct"]["ircr"], 0),
        esc(ircr_a["mode_configured"]), ircr_a["top_n"],
        esc(str(A["fy_end"])), t_assume,
        num(rmeta["existing_kwp"], 0), num(rmeta["existing_bess_kwh"], 0),
        legend([("Grid bill", "s0"), ("PPA payments", "s1"),
                ("No-system bill", "ref")]), ch_woa, t_woa,
        num(ppa * 100, 0), money(woa[0]["total_cost_aud"]), money(wbase),
        money(abs(woa[0]["saving_vs_no_system_aud"])),
        kwh(woa[0]["breakeven_ppa_per_kwh"]), num(ppa * 100, 0),
        money(woa[-1]["saving_vs_no_system_aud"]), woa[-1]["delta_kw"],
        pct(abs(woa[-1]["bill_change_pct"])),
        kwh(woa[0]["breakeven_ppa_per_kwh"]),
        num(max(w["grid_charged_share_of_ppa_pct"] for w in woa), 1),
        num(woa[0]["target_saving_pct"], 0),
        kwh(woa[0]["ppa_for_target_saving_per_kwh"]),
        kwh(min(f for f in floors if f is not None)), num(hurdle, 0),
        alt_html,
        t_econ + t_scale,
        num(rmeta["existing_kwp"], 0), num(rmeta["existing_bess_kwh"], 0),
        num(ref["absorption_understatement_pts"], 2),
        esc(str(m["generated_at"])[:16]), esc(Path(m["source_results"]).parent.name),
        num(rmeta["annual_mwh"], 0), num(rmeta["peak_kw"], 0),
        esc(rmeta["baseline_tariff"]), len(incs))

    if fragment:
        # Artifact hosting supplies <!doctype>, <html>, <head> and <body>; the
        # page contributes only its own title, styles, content and script.
        return "\n".join([
            "<title>%s</title>" % esc(artifact_title or "Additional PV economics"),
            "<style>%s</style>" % css,
            body,
            "<script>%s</script>" % js,
        ])
    return ("<!doctype html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            "<title>Additional PV &mdash; developer economics</title>"
            "<style>%s</style></head><body>%s<script>%s</script></body></html>"
            % (css, body, js))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    p = argparse.ArgumentParser(description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--results", type=Path, required=True)
    p.add_argument("--developer", type=Path, required=True)
    p.add_argument("--out", type=Path, required=True)
    p.add_argument("--focus-kw", type=float, default=FOCUS_KW)
    p.add_argument("--fragment", action="store_true",
                   help="emit title+style+body only, for Artifact hosting, which "
                        "supplies the document wrapper itself")
    p.add_argument("--artifact-title", default=None,
                   help="short gallery name used in --fragment mode")
    p.add_argument("--alt-developer", type=Path, default=None,
                   help="a second developer.json, priced on a different tariff, "
                        "rendered as an alternative-tariff comparison section")
    p.add_argument("--alt-results", type=Path, default=None,
                   help="the results.json that --alt-developer was built from")
    a = p.parse_args(argv)
    res = json.loads(a.results.read_text(encoding="utf-8"))
    dev = json.loads(a.developer.read_text(encoding="utf-8"))
    a.out.parent.mkdir(parents=True, exist_ok=True)
    alt = (json.loads(a.alt_developer.read_text(encoding="utf-8"))
           if a.alt_developer else None)
    alt_res = (json.loads(a.alt_results.read_text(encoding="utf-8"))
               if a.alt_results else None)
    a.out.write_text(build(res, dev, a.focus_kw, a.fragment, a.artifact_title,
                           alt, alt_res), encoding="utf-8")
    print("wrote %s (%.0f kB)" % (a.out, a.out.stat().st_size / 1024))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
