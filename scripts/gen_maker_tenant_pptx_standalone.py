"""Populate the tenant value-proposition deck against a *standalone-connection*
counterfactual instead of a retail product quote.

The shipped deck compares life inside the embedded network against a bundled
retail tariff (Synergy Business Flexi). That comparison has two weaknesses: the
retail rates go stale the moment they are quoted, and they are not built on the
same cost stack as the embedded-network column, so the two halves of the slide
are not measured with the same ruler.

This version replaces the left column with the tenant's own load priced through
*our* cost stack as if the Premises held its own Western Power connection. Both
columns then use identical energy, environmental, GreenPower, network, reserve
capacity and market-fee assumptions, and the only two things that differ are the
ones that actually matter:

* **Reserve capacity.** A standalone tenant carries its own peak intervals. The
  Maker takes ~46% of the site's energy but ~54% of its capacity liability, so
  aggregation inside the embedded network is worth real money.
* **Network.** On an energy-weighted tariff a standalone connection pays roughly
  its proportional share. On a demand tariff it pays the whole tier fixed charge
  again rather than a share of one, which is the bulk of the difference.

Every figure is read from ``alt_comparison.json`` produced by
``l56_maker_alt_compare.py`` -- nothing is recomputed here, so the deck and the
analysis behind it cannot drift apart.

The assumptions get their own page. They will not fit in the page-4 disclaimer
box at a legible size: the shipped disclaimer already fills 5.10 of its 5.18
inches at 7pt, and the basis of this comparison needs roughly twice the text the
retail comparison did. Cramming it in at 5pt would satisfy the letter of
"disclosed" and none of the intent, so page 4's disclaimer keeps the legal
boilerplate and points at page 5, which carries the full basis in readable type.

    python scripts/gen_maker_tenant_pptx_standalone.py \\
        --template <deck>.pptx --analysis <run>/alt_comparison.json \\
        --tariff RT36 --out <run>/deck.pptx
"""
from __future__ import annotations

import argparse
import copy
import json
import sys
from pathlib import Path

from pptx.oxml.ns import qn

REPO = Path(__file__).resolve().parents[1]

# Cost-stack keys -> the line they appear on, in slide order. Mirrors
# gen_maker_tenant_pptx.COMPONENT_LINES so both decks group identically.
COMPONENT_LINES = [
    ("Energy", ["energy"]),
    ("Environmental (Mandatory)", ["lgc", "stc"]),
    ("100% GreenPower", ["renewable_product"]),
    ("Network", ["network"]),
    ("Reserve Capacity", ["ircr"]),
    ("Market Fees", ["market_fees", "ess"]),
]

ASSUMPTIONS_TITLE = "Assumptions and Basis of Preparation"


def money(x):
    """Negatives read '-$1,234', not '$-1,234'. The benefit can go negative."""
    sign = "-" if x < 0 else ""
    return sign + "$" + format(round(abs(x)), ",.0f")


def kwh(x):
    return format(round(x), ",.0f")


def cents(x, dp=2):
    return format(x, ",.%df" % dp)


def set_cell(table, row, col, text):
    """Replace a cell's text, keeping the first run's formatting."""
    para = table.cell(row, col).text_frame.paragraphs[0]
    if para.runs:
        para.runs[0].text = text
        for extra in para.runs[1:]:
            extra.text = ""
    else:
        para.add_run().text = text


def set_paragraph(para, text: str) -> None:
    para.runs[0].text = text
    for extra in para.runs[1:]:
        extra.text = ""


def delete_paragraph(para) -> None:
    para._p.getparent().remove(para._p)


def replace_in_runs(text_frame, old: str, new: str) -> bool:
    """Swap a substring inside whichever run holds it.

    Editing the run rather than the paragraph keeps line breaks, bullets and
    character formatting intact -- the column headings carry a soft break that a
    paragraph-level rewrite would destroy.
    """
    for para in text_frame.paragraphs:
        for run in para.runs:
            if old in run.text:
                run.text = run.text.replace(old, new)
                return True
    return False


def _substantive_run(cell):
    """The run carrying the cell's actual label, not a leading '= ' or 'x '."""
    runs = [r for para in cell.text_frame.paragraphs for r in para.runs if r.text.strip()]
    return max(runs, key=lambda r: len(r.text)) if runs else None


def harmonise_style(target, reference, rows: range) -> None:
    """Copy run formatting cell-by-cell from the reference table.

    The left column's rows were laid out for a different calculation -- an
    on-peak / off-peak / GreenPower block -- so their inherited weights and
    sizes do not line up with the cost-stack rows now sitting in them, and
    cells that were empty in the template have no run properties at all. Taking
    the formatting from the matching cell of the right-hand table makes the two
    columns read as one object, which is the whole point of the redesign.
    """
    for row in rows:
        for col in range(3):
            src = _substantive_run(reference.cell(row, col))
            if src is None:
                continue
            src_rpr = src._r.get_or_add_rPr()
            for para in target.cell(row, col).text_frame.paragraphs:
                for run in para.runs:
                    if not run.text.strip():
                        continue
                    old = run._r.find(qn("a:rPr"))
                    if old is not None:
                        run._r.remove(old)
                    run._r.insert(0, copy.deepcopy(src_rpr))


def component_cents(series: dict) -> list[tuple[str, float]]:
    c = series["components_c_per_kwh"]
    return [(label, sum(c[k] for k in keys)) for label, keys in COMPONENT_LINES]


def build(analysis: dict, tariff: str) -> dict:
    """Everything the slide needs, entirely from the analysis JSON."""
    alloc = analysis["allocation"]
    inp = analysis["inputs"]
    ps = analysis["priced_series"][tariff]
    standalone, embedded_site = ps["maker_standalone"], ps["site_with_renewables"]

    ttc = alloc["maker_ttc_kwh"]
    grid_parcel = alloc["maker_grid_import_kwh"]
    solar_parcel = alloc["maker_solar_kwh"]
    solar_c = inp["solar_electricity_price_aud_per_kwh"] * 100.0
    imc_c = inp["import_management_price_aud_per_kwh"] * 100.0

    site_rate_c = embedded_site["unit_c_per_kwh"]
    iec = site_rate_c / 100.0 * grid_parcel
    sec = solar_c / 100.0 * solar_parcel
    imc = imc_c / 100.0 * grid_parcel
    case_a = iec + sec + imc
    b2 = standalone["total_aud"]

    return {
        "tariff": tariff,
        "ttc_kwh": ttc,
        "standalone": {
            "lines": component_cents(standalone),
            "total_c": standalone["unit_c_per_kwh"],
            "kwh": standalone["kwh"],
            "charge_aud": b2,
            "unit_c": b2 / ttc * 100.0,
        },
        "embedded": {
            "lines": component_cents(embedded_site),
            "total_c": site_rate_c,
            "grid_kwh": grid_parcel,
            "solar_kwh": solar_parcel,
            "grid_pct": 100.0 * grid_parcel / ttc,
            "solar_pct": 100.0 * solar_parcel / ttc,
            "iec_aud": iec, "sec_aud": sec, "imc_aud": imc,
            "solar_c": solar_c, "imc_c": imc_c,
            "total_aud": case_a, "unit_c": case_a / ttc * 100.0,
        },
        "benefit_aud": b2 - case_a,
        "benefit_c_per_kwh": (b2 - case_a) / ttc * 100.0,
    }


def assumption_blocks(analysis: dict, d: dict) -> list[tuple[str, list[str]]]:
    """The full basis of preparation, grouped for the assumptions page."""
    inp = analysis["inputs"]
    t = d["tariff"]
    return [
        ("Basis of comparison", [
            "The “no Embedded Network” comparison is not a retail quotation. It prices your "
            "consumption as though the Premises held its own standalone Western Power connection, "
            "using the same cost stack, tariff and unit rates as the Embedded Network column, so "
            "that the two columns are measured on a consistent basis. Your own half-hourly demand "
            "sets the network demand charge and your own peak intervals set the reserve capacity "
            "charge. It assumes a standalone connection could be obtained on the %s tariff; this "
            "has not been tested with Western Power, and no such connection is offered by "
            "Enpowered." % t,
            "Your estimated consumption is based on historical consumption data from Makers "
            "Group’s WA facility located at 12 Dyer Rd, Bassendean and a good-faith estimate of "
            "the time of use of electricity based on our understanding of operations. Estimated "
            "annual consumption is %s kWh over the 12 months to 31 August 2026." % kwh(d["ttc_kwh"]),
            "The estimated charges and fees set out in this analysis are dependent upon your load "
            "and/or consumption patterns. Deviations in your actual load and/or consumption "
            "patterns could have a material impact on these charges and fees.",
        ]),
        ("Grid cost assumptions", [
            "The negotiable charges for grid-imported electricity used in this calculation are "
            "based on Enpowered’s tender results for electricity supply to the site, conducted "
            "in December 2025.",
            "Network charges (passthrough) are calculated on the Western Power %s tariff using the "
            "2026/27 Western Power Price List, unadjusted, applied to the whole 12-month period as "
            "a single billing period." % t,
            "Reserve capacity is calculated at a Reserve Capacity Price of $%s per MW of "
            "Individual Reserve Capacity Requirement per annum (Capacity Year 2026-27). The "
            "requirement is estimated as the median of the twelve highest weekday 17:00-19:00 "
            "intervals in the Hot Season (December to March), scaled by a coincidence factor of "
            "%.2f to reflect that a customer's own busiest intervals are not the intervals at "
            "which the SWIS peaks. The same method and the same factor are applied to both "
            "columns."
            % (format(inp["reserve_capacity_price_aud_per_mw_ircr_year"], ",.0f"),
               inp.get("ircr_median_factor", 1.0)),
            "Environmental charges assume Large-scale Generation Certificates at $%.2f and "
            "Small-scale Technology Certificates at $%.2f per certificate. GreenPower is charged "
            "at %.3f c/kWh before loss factors."
            % (inp["lgc_spot_aud_per_cert"], inp["stc_spot_aud_per_cert"],
               inp["greenpower_aud_per_mwh_excl_loss"] / 10.0),
            "Energy, environmental, GreenPower and market fee charges are grossed up by a "
            "distribution loss factor of %.4f and a transmission loss factor of %.4f. Network and "
            "reserve capacity charges are not subject to loss factors."
            % (inp["dlf"], inp["tlf"]),
            "The solar electricity price and the import management price are CPI escalated under "
            "your Electricity Supply Agreement. The contracted rates of %.2f c/kWh and %.1f c/kWh, "
            "quoted at %s, are escalated by a factor of %.6f to %.4f c/kWh and %.4f c/kWh at the "
            "%s operation start (%s)."
            % (inp["solar_electricity_price_quoted_aud_per_kwh"] * 100,
               inp["import_management_price_quoted_aud_per_kwh"] * 100,
               inp["price_escalation"]["base_date"], inp["price_escalation"]["factor"],
               inp["solar_electricity_price_aud_per_kwh"] * 100,
               inp["import_management_price_aud_per_kwh"] * 100,
               inp["price_escalation"]["operation_start"],
               inp["price_escalation"]["method"]),
        ]),
        ("Data, modelling and exclusions", [
            "Consumption data for the Bassendean facility was supplied on an hourly basis and "
            "apportioned evenly across each half hour. Actual within-hour peaks will be higher, "
            "which would increase the network demand and reserve capacity charges in the “no "
            "Embedded Network” column, and therefore understates the benefit shown.",
            "The site import ratio, and the split of your consumption between grid and solar "
            "supply, are modelled on the site’s solar and battery system operating over the 12 "
            "months to 31 August 2026. Actual generation, battery operation and the resulting "
            "split will vary.",
            "All amounts are exclusive of GST and exclude daily supply charges, which apply to "
            "both columns.",
        ]),
    ]


def add_assumptions_slide(prs, blocks: list[tuple[str, list[str]]]) -> None:
    """A page-5 assumptions slide on the same layout as page 4.

    The layout carries the deck's rules and title styling; its picture
    placeholder is dropped because this page is all text.
    """
    from pptx.util import Inches, Pt

    source = prs.slides[3]
    slide = prs.slides.add_slide(source.slide_layout)
    for shape in list(slide.shapes):
        ph = getattr(shape, "placeholder_format", None)
        if ph is not None and ph.idx == 0:
            shape.text_frame.text = ASSUMPTIONS_TITLE
        elif ph is not None and ph.type is not None and "PICTURE" in str(ph.type):
            shape._element.getparent().remove(shape._element)

    # add_slide does not carry the page-number placeholder across. Clone page
    # 4's: it holds a slidenum field, so it renders the right number by itself.
    for shape in source.shapes:
        if "Slide Number" in shape.name:
            clone = copy.deepcopy(shape._element)
            clone.nvSpPr.cNvPr.set("id", "900")
            # PowerPoint recalculates the field on open, but a converter that
            # does not would otherwise render the copied page's number.
            ns = "{http://schemas.openxmlformats.org/drawingml/2006/main}"
            for fld in clone.iter(ns + "fld"):
                for node in fld.iter(ns + "t"):
                    node.text = str(len(prs.slides))
            slide.shapes._spTree.append(clone)
            break

    box = slide.shapes.add_textbox(Inches(0.41), Inches(1.05),
                                   prs.slide_width - Inches(0.82), Inches(5.9))
    tf = box.text_frame
    tf.word_wrap = True
    first = True
    for heading, items in blocks:
        para = tf.paragraphs[0] if first else tf.add_paragraph()
        run = para.add_run()
        run.text = heading
        run.font.size = Pt(10)
        run.font.bold = True
        para.space_before = Pt(0 if first else 8)
        para.space_after = Pt(2)
        first = False
        for item in items:
            p2 = tf.add_paragraph()
            r2 = p2.add_run()
            r2.text = "•  " + item
            r2.font.size = Pt(8.5)
            p2.space_after = Pt(3)


def populate(template: Path, out: Path, d: dict, analysis: dict) -> None:
    from pptx import Presentation

    prs = Presentation(str(template))
    slide = prs.slides[3]
    tables = {sh.name: sh.table for sh in slide.shapes if sh.has_table}
    boxes = {sh.name: sh.text_frame for sh in slide.shapes
             if sh.has_text_frame and not sh.has_table}
    s, e = d["standalone"], d["embedded"]
    t = d["tariff"]

    # ---- headings: name the basis and the tariff on both columns ----------
    replace_in_runs(boxes["TextBox 33"], "Grid Imported - no Embedded Network",
                    "Standalone Grid Connection – no Embedded Network")
    for name in ("TextBox 33", "TextBox 35"):
        para = boxes[name].paragraphs[-1]
        if para.runs:
            para.runs[-1].text = para.runs[-1].text.rstrip() + " – %s" % t

    # ---- left: consumption, all of it from the grid -----------------------
    t4 = tables["Table 4"]
    set_cell(t4, 0, 0, "Standalone Grid Connection")
    set_cell(t4, 1, 1, kwh(d["ttc_kwh"]));      set_cell(t4, 1, 2, "100%")
    set_cell(t4, 2, 0, "Supplied from the grid")
    set_cell(t4, 2, 1, kwh(d["ttc_kwh"]));      set_cell(t4, 2, 2, "100%")
    set_cell(t4, 3, 0, "Supplied from solar system")
    set_cell(t4, 3, 1, "0");                    set_cell(t4, 3, 2, "0%")

    # ---- left: the standalone cost stack, laid out like the right column --
    t5 = tables["Table 5"]
    set_cell(t5, 0, 0, "Grid Cost (Standalone Grid Connection, %s)" % t)
    set_cell(t5, 1, 0, "‘Negotiable’ charges")
    set_cell(t5, 5, 0, "Passthrough charges")
    for row, (label, c) in zip((2, 3, 4, 6, 7, 8), s["lines"]):
        set_cell(t5, row, 0, label)
        set_cell(t5, row, 1, cents(c))
        set_cell(t5, row, 2, "c/kWh")
    set_cell(t5, 9, 0, "Total")
    set_cell(t5, 9, 1, cents(s["total_c"]));    set_cell(t5, 9, 2, "c/kWh")
    set_cell(t5, 10, 0, "x Total electricity consumption")
    set_cell(t5, 10, 1, kwh(s["kwh"]));         set_cell(t5, 10, 2, "kWh p.a.")
    set_cell(t5, 11, 0, "= Grid Electricity Charge")
    set_cell(t5, 11, 1, "");                    set_cell(t5, 11, 2, money(s["charge_aud"]))
    for col in range(3):
        set_cell(t5, 12, col, "")

    # ---- right: unchanged mechanic, current numbers -----------------------
    t8 = tables["Table 8"]
    set_cell(t8, 1, 1, kwh(d["ttc_kwh"]));      set_cell(t8, 1, 2, "100%")
    set_cell(t8, 2, 1, kwh(e["grid_kwh"]));     set_cell(t8, 2, 2, "%.0f%%" % e["grid_pct"])
    set_cell(t8, 3, 1, kwh(e["solar_kwh"]));    set_cell(t8, 3, 2, "%.0f%%" % e["solar_pct"])

    t28 = tables["Table 28"]
    set_cell(t28, 0, 0, "Site Grid Cost (%s)" % t)
    for row, (_label, c) in zip((2, 3, 4, 6, 7, 8), e["lines"]):
        set_cell(t28, row, 1, cents(c))
    set_cell(t28, 9, 1, cents(e["total_c"]))
    set_cell(t28, 10, 1, kwh(e["grid_kwh"]));   set_cell(t28, 11, 2, money(e["iec_aud"]))
    set_cell(t28, 13, 1, cents(e["solar_c"]))
    set_cell(t28, 14, 1, kwh(e["solar_kwh"]));  set_cell(t28, 15, 2, money(e["sec_aud"]))
    set_cell(t28, 17, 1, cents(e["imc_c"]))
    set_cell(t28, 18, 1, kwh(e["grid_kwh"]));   set_cell(t28, 19, 2, money(e["imc_aud"]))

    # Rows 0-11 of the two tables are now the same object in two columns, so the
    # left table takes its type from the right one rather than from whatever the
    # retail layout happened to leave behind.
    harmonise_style(t5, t28, range(0, 12))

    # ---- totals and the benefit ------------------------------------------
    set_cell(tables["Table 29"], 0, 2, money(s["charge_aud"]))
    set_cell(tables["Table 29"], 1, 2, "%s c/kWh" % cents(s["unit_c"]))
    set_cell(tables["Table 31"], 0, 2, money(e["total_aud"]))
    set_cell(tables["Table 31"], 1, 2, "%s c/kWh" % cents(e["unit_c"]))
    set_cell(tables["Table 1"], 0, 2, money(d["benefit_aud"]))

    # ---- disclaimer: legal text stays, assumptions move to page 5 ---------
    # The shipped bullets name the Synergy retail product as the comparison and
    # the wrong price-list year. Both are now false, so they must not survive;
    # their replacements are on the assumptions page.
    disc = boxes["TextBox 34"]
    set_paragraph(disc.paragraphs[3],
                  "The charges and fees contained in this analysis are estimates only, and are "
                  "subject to the qualifications and assumptions set out on page 5, which should "
                  "be read together with this analysis.")
    for idx in (7, 6, 5, 4):        # descending, so earlier indices stay valid
        delete_paragraph(disc.paragraphs[idx])

    add_assumptions_slide(prs, assumption_blocks(analysis, d))

    out.parent.mkdir(parents=True, exist_ok=True)
    prs.save(str(out))


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--template", type=Path, required=True)
    ap.add_argument("--analysis", type=Path, required=True,
                    help="alt_comparison.json from l56_maker_alt_compare.py")
    ap.add_argument("--tariff", default="RT36")
    ap.add_argument("--out", type=Path, required=True)
    ap.add_argument("--json-out", type=Path, default=None)
    a = ap.parse_args(argv)

    analysis = json.loads(a.analysis.read_text(encoding="utf-8"))
    if a.tariff not in analysis["priced_series"]:
        raise SystemExit("tariff %s not priced in %s (have: %s)"
                         % (a.tariff, a.analysis, ", ".join(analysis["priced_series"])))
    d = build(analysis, a.tariff)
    populate(a.template, a.out, d, analysis)
    if a.json_out:
        a.json_out.parent.mkdir(parents=True, exist_ok=True)
        a.json_out.write_text(json.dumps(d, indent=2, default=str), encoding="utf-8")

    s, e = d["standalone"], d["embedded"]
    say = print
    say("=" * 76)
    say("The Maker  |  %s  |  %s kWh p.a." % (d["tariff"], kwh(d["ttc_kwh"])))
    say("=" * 76)
    say("NO EMBEDDED NETWORK — standalone grid connection")
    for label, c in s["lines"]:
        say("    %-28s %6s c/kWh" % (label, cents(c)))
    say("    %-28s %6s c/kWh  x %s kWh" % ("Total", cents(s["total_c"]), kwh(s["kwh"])))
    say("  TOTAL %s  = %s c/kWh" % (money(s["charge_aud"]), cents(s["unit_c"])))
    say("")
    say("ENPOWERED EMBEDDED NETWORK")
    say("  from grid  %s kWh (%.0f%%)   from solar %s kWh (%.0f%%)"
        % (kwh(e["grid_kwh"]), e["grid_pct"], kwh(e["solar_kwh"]), e["solar_pct"]))
    for label, c in e["lines"]:
        say("    %-28s %6s c/kWh" % (label, cents(c)))
    say("    %-28s %6s c/kWh -> %s" % ("Total", cents(e["total_c"]), money(e["iec_aud"])))
    say("  solar @ %s c = %s" % (cents(e["solar_c"]), money(e["sec_aud"])))
    say("  import management @ %s c = %s" % (cents(e["imc_c"]), money(e["imc_aud"])))
    say("  TOTAL %s  = %s c/kWh" % (money(e["total_aud"]), cents(e["unit_c"])))
    say("")
    say("BENEFIT %s/yr  (%s c/kWh)" % (money(d["benefit_aud"]), cents(d["benefit_c_per_kwh"])))
    say("")
    say("wrote %s (%.1f MB)" % (a.out, a.out.stat().st_size / 1e6))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
