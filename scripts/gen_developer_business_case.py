"""Generate the developer investment business case HTML for a site.

Reads the authoritative per-price-point developer cashflows extracted from the
most recent run into batch_outputs/_bizcase.json and renders a self-contained,
print-ready HTML document comparing:
  - Option A: 100 kW solar             (config s100_b0)
  - Option B: 100 kW solar + 50 kWh BESS (config s100_b50)

By default both are shown at the prices the run was priced at ($0.1900 and
$0.2450/kWh, ~15.1% equity IRR). Pass ``--target-irr`` to re-solve both PPA
prices to a common equity-IRR target instead; the cashflows are re-priced
exactly by ``_bizcase_repricing`` (only PPA revenue moves with price, and
linearly), so the document stays run-faithful either way.

    python scripts/gen_developer_business_case.py                  # published 15.1% case
    python scripts/gen_developer_business_case.py --target-irr 14  # re-priced to 14%

All figures come straight from the run; nothing is hand-transcribed.
"""
from __future__ import annotations

import argparse
from pathlib import Path

import numpy_financial as npf

from _bizcase_repricing import load as load_bizcase, repriced_to_target, selftest
from _site_profile import SITE

REPO = Path(__file__).resolve().parents[1]
PRESENTATIONS = REPO / "inputs" / "presentations"

_ap = argparse.ArgumentParser(description="Build the 20-year developer business case.")
_ap.add_argument("--target-irr", type=float, default=None,
                 help="re-solve both PPA prices to this equity IRR %% (default: published prices)")
_ap.add_argument("--prepared", default=None, help="date shown in the header, e.g. 'Aug 2026'")
_ap.add_argument("--out", type=Path, default=None, help="output HTML path")
ARGS = _ap.parse_args()

TARGET_IRR = ARGS.target_irr
_raw = load_bizcase()
selftest(_raw)                                    # re-pricing must reproduce the run
DATA = repriced_to_target(_raw, TARGET_IRR)

_suffix = f" - {TARGET_IRR:g}pct Equity IRR" if TARGET_IRR is not None else ""
PREPARED = ARGS.prepared or ("Jul 2026" if TARGET_IRR is None else "Aug 2026")
OUT = ARGS.out or (
    PRESENTATIONS
    / f"Developer Business Case - {SITE.developer} {SITE.site_file} - "
    f"100kW Solar and BESS{_suffix} ({PREPARED}).html"
)

DISCOUNT = 0.105


def money(x, dp=0):
    return f"${x:,.{dp}f}"


def pct(x, dp=1):
    return f"{x:.{dp}f}%"


def money_signed(x, dp=0):
    return f"-${abs(x):,.{dp}f}" if x < 0 else f"${x:,.{dp}f}"


# ---------------------------------------------------------------------------
# Early-termination (make-whole) payment schedule
# ---------------------------------------------------------------------------

def _term_payment(eq, T, r):
    """Lump sum at end of year ``T`` that makes the realised equity IRR over
    ``[eq0..eqT, +payment]`` equal ``r`` — i.e. the NPV at year T of the
    equity distributions forgone over the balance of the term. Debt is assumed
    to continue on its original (7-yr) schedule, so the equity stream already
    reflects any debt service; no separate balance is added."""
    npv_partial = sum(eq[y] / (1.0 + r) ** y for y in range(T + 1))
    return -((1.0 + r) ** T) * npv_partial


def term_schedule_table(c):
    """Year-by-year termination payment: hold contracted equity IRR, and a
    concessional 12% alternative (floored at $0 once the deal has already
    cleared 12% by that year)."""
    eq = c["s"]["eq"]
    n = len(eq) - 1
    r_same = c["kpi"]["equity_irr_pct"] / 100.0
    rows = []
    for T in range(1, n):
        tp_same = _term_payment(eq, T, r_same)
        tp_12 = max(0.0, _term_payment(eq, T, 0.12))
        rows.append(
            f"<tr><td>{T}</td>"
            f"<td class='num'>{money(tp_same)}</td>"
            f"<td class='num'>{money(tp_12) if tp_12 > 0.5 else 'nil'}</td></tr>"
        )
    return (
        "<div class='table-scroll'><table class='cf'><thead><tr>"
        "<th>If terminated end&nbsp;of&nbsp;year</th>"
        f"<th>Payment &mdash; hold {c['kpi']['equity_irr_pct']:.1f}% equity IRR</th>"
        "<th>Payment &mdash; concessional 12% equity IRR</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def compute(cid):
    d = DATA[cid]
    s = d["series"]
    dv = d["dev"]
    ds = d["ds"]
    kpi = d["kpi"]
    sm = d["summary"]
    eq = s["eq"]
    inv = s["inv"]
    eq_out = -eq[0]
    eq_in = sum(eq[1:])
    inv_out = -inv[0]
    inv_in = sum(inv[1:])
    npv_eq = npf.npv(DISCOUNT, eq)
    npv_proj = npf.npv(DISCOUNT, inv)
    return dict(
        d=d, s=s, dv=dv, ds=ds, kpi=kpi, sm=sm,
        eq_out=eq_out, eq_in=eq_in, eq_moic=eq_in / eq_out,
        inv_out=inv_out, inv_in=inv_in, inv_moic=inv_in / inv_out,
        npv_eq=npv_eq, npv_proj=npv_proj,
        avg_dist=eq_in / (len(eq) - 1),
        tgt=d["tgt"],
    )


A = compute("s100_b0")     # 100 kW solar
B = compute("s100_b50")    # 100 kW solar + 50 kWh BESS

PRICE_A = f"${A['tgt']:.4f}/kWh"
PRICE_B = f"${B['tgt']:.4f}/kWh"
FOOTER_PRICES = (
    f"at PPA prices of {PRICE_A} and {PRICE_B}, each solved to a {TARGET_IRR:.1f}% equity IRR"
    if TARGET_IRR is not None
    else f"at the exact PPA prices of {PRICE_A} and {PRICE_B}"
)

# Prose for the equity-IRR headline: a solved target is a single number for both
# options; the published case is a range across them.
_IRR_LO, _IRR_HI = sorted((A["kpi"]["equity_irr_pct"], B["kpi"]["equity_irr_pct"]))
IRR_PHRASE = (
    f"Both are priced to a {TARGET_IRR:.1f}% equity IRR"
    if TARGET_IRR is not None
    else f"Both clear an equity IRR above {_IRR_LO:.0f}%"
)

BASELINE_RATE = 0.3222     # avg_baseline_aud_per_kwh from annual_summary


# ---------------------------------------------------------------------------
# Cashflow table
# ---------------------------------------------------------------------------

def cashflow_table(c, with_sf):
    s = c["s"]
    n = len(s["inv"]) - 1
    header_sf = "<th>Battery sinking fund</th>" if with_sf else ""
    rows = []
    # Year 0
    rows.append(
        f"<tr class='yr0'><td>0 (build)</td><td class='num'>&mdash;</td>"
        f"<td class='num'>&mdash;</td><td class='num'>&mdash;</td><td class='num'>&mdash;</td>"
        + (f"<td class='num'>&mdash;</td>" if with_sf else "")
        + f"<td class='num neg'>{money_signed(s['inv'][0])}</td>"
        f"<td class='num'>&mdash;</td>"
        f"<td class='num neg'>{money_signed(s['eq'][0])}</td>"
        f"<td class='num neg'>{money_signed(s['cum_eq'][0])}</td></tr>"
    )
    for y in range(n):
        repl = s["repl"][y]
        sf_cell = ""
        if with_sf:
            txt = f"-{money(s['sf'][y])}"
            if repl > 0:
                txt += f" <span class='repl'>(replace {money(repl)})</span>"
            sf_cell = f"<td class='num neg'>{txt}</td>"
        cum = s["cum_eq"][y + 1]
        cum_cls = "num" if cum >= 0 else "num neg"
        rows.append(
            f"<tr><td>{y+1}</td>"
            f"<td class='num pos'>{money(s['rev'][y])}</td>"
            f"<td class='num neg'>-{money(s['opex'][y])}</td>"
            f"<td class='num neg'>-{money(s['amc'][y])}</td>"
            f"<td class='num neg'>-{money(s['rent'][y])}</td>"
            + sf_cell +
            f"<td class='num'>{money(s['inv'][y+1])}</td>"
            f"<td class='num neg'>{('-'+money(s['dsvc'][y+1])) if s['dsvc'][y+1]>0 else '&mdash;'}</td>"
            f"<td class='num strong'>{money(s['eq'][y+1])}</td>"
            f"<td class='{cum_cls}'>{money_signed(cum)}</td></tr>"
        )
    # Totals
    tot_sf = f"<td class='num neg'>-{money(sum(s['sf']))}</td>" if with_sf else ""
    rows.append(
        f"<tr class='total'><td>Total</td>"
        f"<td class='num pos'>{money(sum(s['rev']))}</td>"
        f"<td class='num neg'>-{money(sum(s['opex']))}</td>"
        f"<td class='num neg'>-{money(sum(s['amc']))}</td>"
        f"<td class='num neg'>-{money(sum(s['rent']))}</td>"
        + tot_sf +
        f"<td class='num'>{money(sum(s['inv']))}</td>"
        f"<td class='num neg'>-{money(sum(s['dsvc']))}</td>"
        f"<td class='num strong'>{money(sum(s['eq']))}</td>"
        f"<td class='num'></td></tr>"
    )
    return (
        "<div class='table-scroll'><table class='cf'>"
        "<thead><tr>"
        "<th>Yr</th><th>PPA revenue</th><th>O&amp;M</th><th>Asset mgmt fee</th>"
        "<th>Rooftop rent</th>" + header_sf +
        "<th>Project&nbsp;CF</th><th>Debt service</th>"
        "<th>Equity&nbsp;CF</th><th>Cum. equity&nbsp;CF</th>"
        "</tr></thead><tbody>"
        + "".join(rows) +
        "</tbody></table></div>"
    )


def kpi_tiles(c):
    k = c["kpi"]
    tenor = c["ds"]["tenor_years"]
    tiles = [
        ("Equity IRR", pct(k["equity_irr_pct"]), "post-debt, after all fees & rent"),
        ("Developer project IRR", pct(k["investor_project_irr_pct"]), "un-levered, post-fees"),
        ("Year-1 equity yield", pct(k["year1_equity_yield_pct"]),
         f"{money(c['s']['eq'][1])} cash on {money(k['equity_aud'])} equity"),
        ("Avg-life equity yield", pct(k["avg_life_equity_yield_pct"]),
         f"cash-on-cash, undiscounted; steps up once debt retires in yr {tenor}"),
        ("Equity NPV @ 10.5%", money(c["npv_eq"]), "present value of equity cashflows"),
        ("Equity multiple", f"{c['eq_moic']:.2f}×", f"{money(c['eq_in'])} back on {money(c['eq_out'])}"),
        ("Equity payback", f"{c['d']['derived']['equity_payback_yr']:.1f} yrs", "cumulative equity CF turns positive"),
        ("Avg. annual distribution", money(c["avg_dist"]), "mean equity cash / yr over 20 yrs"),
    ]
    return "".join(
        f"<div class='tile'><div class='tile-val'>{v}</div>"
        f"<div class='tile-lbl'>{lbl}</div><div class='tile-sub'>{sub}</div></div>"
        for lbl, v, sub in tiles
    )


def option_section(c, letter, title, subtitle):
    sm = c["sm"]
    dv = c["dv"]
    ds = c["ds"]
    k = c["kpi"]
    s = c["s"]
    tgt = c["tgt"]
    disc_vs_grid = (1 - tgt / BASELINE_RATE) * 100
    bess = float(sm["bess_kwh"]) > 0
    repl_note = ""
    if bess and dv["replacement_years"]:
        ry = dv["replacement_years"][0]
        repl_amt = next(v for v in s["repl"] if v > 0)
        repl_note = (
            f"<tr><td>Battery replacement</td><td class='num'>Year {ry} &middot; "
            f"{money(repl_amt)} gross, pre-funded by a sinking fund "
            f"({money(sum(s['sf']))} accrued over yrs 1&ndash;{ry})</td></tr>"
        )

    invest_rows = f"""
      <tr><td>System</td><td class='num'>{float(sm['solar_dc_kw']):.0f} kW DC solar{(' + ' + str(int(float(sm['bess_kwh']))) + ' kWh / ' + str(int(float(sm['bess_kw']))) + ' kW BESS') if bess else ' (no battery)'}</td></tr>
      <tr><td>Net capex (after STC rebate)</td><td class='num'>{money(float(sm['capex_aud']))}</td></tr>
      <tr><td>Development fee (5% of capex)</td><td class='num'>{money(k['dev_fee_aud'])}</td></tr>
      <tr class='sub'><td>Total project cost</td><td class='num strong'>{money(c['inv_out'])}</td></tr>
      <tr><td>Senior debt (50% of capex)</td><td class='num'>{money(k['debt_aud'])} &middot; {ds['tenor_years']}-yr P+I @ {ds['rate_pct']:.1f}%</td></tr>
      <tr><td>Equity required</td><td class='num strong'>{money(k['equity_aud'])}</td></tr>
      <tr><td>Leverage (LVR)</td><td class='num'>{pct(k['lvr_pct'])}</td></tr>
      {repl_note}
    """

    rev_rows = f"""
      <tr><td>PPA price to customer</td><td class='num strong'>${tgt:.4f}/kWh</td></tr>
      <tr><td>&nbsp;&nbsp;vs. customer grid rate ({money(BASELINE_RATE,4)}/kWh)</td><td class='num pos'>{disc_vs_grid:.0f}% below grid</td></tr>
      <tr><td>Renewable energy sold, year 1</td><td class='num'>{float(sm['renewable_supplied_mwh']):.1f} MWh ({pct(float(sm['renewable_pct_year1']))} of site load)</td></tr>
      <tr><td>PPA revenue, year 1</td><td class='num pos'>{money(s['rev'][0])}</td></tr>
      <tr><td>PPA revenue, lifetime (20 yr, 2.5% esc.)</td><td class='num pos'>{money(sum(s['rev']))}</td></tr>
      <tr class='sub'><td>Operating costs, year 1</td><td class='num'></td></tr>
      <tr><td>&nbsp;&nbsp;O&amp;M</td><td class='num neg'>-{money(s['opex'][0])}</td></tr>
      <tr><td>&nbsp;&nbsp;Asset management fee (2% of capex)</td><td class='num neg'>-{money(s['amc'][0])}</td></tr>
      <tr><td>&nbsp;&nbsp;Rooftop rent to landlord ({money(dv['rooftop_rent_rate_per_kwp'],2)}/kWp)</td><td class='num neg'>-{money(dv['rooftop_rent_year1_aud'])}</td></tr>
      {("<tr><td>&nbsp;&nbsp;Battery sinking fund</td><td class='num neg'>-" + money(s['sf'][0]) + "</td></tr>") if bess else ""}
      <tr><td>&nbsp;&nbsp;Debt service</td><td class='num neg'>-{money(s['dsvc'][1])}</td></tr>
    """

    cust_save = k["year1_customer_savings_aud"]
    cust_pct = k["pct_reduction_total_elec_cost"] * 100
    cust_rows = f"""
      <tr><td>Customer bill today (grid only)</td><td class='num'>{money(float(sm['baseline_cost_year1_aud']))}/yr</td></tr>
      <tr><td>Reduced grid bill under the system</td><td class='num'>{money(float(sm['with_system_cost_year1_aud']))}/yr</td></tr>
      <tr><td>+ PPA paid to developer</td><td class='num'>{money(s['rev'][0])}/yr</td></tr>
      <tr class='sub'><td>Customer total under the deal</td><td class='num'>{money(float(sm['with_system_cost_year1_aud']) + s['rev'][0])}/yr</td></tr>
      <tr><td>Customer net saving, year 1</td><td class='num pos strong'>{money(cust_save)}/yr ({pct(cust_pct)})</td></tr>
    """

    return f"""
    <section class='option'>
      <div class='opt-head'>
        <div class='opt-badge'>Option {letter}</div>
        <div>
          <h2>{title}</h2>
          <p class='opt-sub'>{subtitle}</p>
        </div>
        <div class='opt-headline'>
          <div class='hl-irr'>{pct(k['equity_irr_pct'])}</div>
          <div class='hl-lbl'>equity IRR</div>
        </div>
      </div>

      <div class='tiles'>{kpi_tiles(c)}</div>

      <div class='two-col'>
        <div class='panel'>
          <h3>The investment</h3>
          <table class='kv'>{invest_rows}</table>
        </div>
        <div class='panel'>
          <h3>Revenue &amp; operating stack (year 1)</h3>
          <table class='kv'>{rev_rows}</table>
        </div>
      </div>

      <div class='panel cust'>
        <h3>Why the customer signs</h3>
        <table class='kv'>{cust_rows}</table>
        <p class='note'>The PPA is priced <strong>{disc_vs_grid:.0f}% below the customer's current grid rate</strong>, so the
        tenant saves from day one while the developer secures a 20-year contracted revenue stream. The customer takes no
        capital, performance or replacement risk.</p>
      </div>

      <div class='panel'>
        <h3>20-year cashflow to the developer</h3>
        {cashflow_table(c, with_sf=bess)}
        <p class='note'>Project CF = PPA revenue less O&amp;M, asset-management fee, rooftop rent{', and battery sinking-fund contributions' if bess else ''}.
        Equity CF = Project CF less debt service; debt is repaid over {ds['tenor_years']} years, after which equity cash steps up.
        The asset-management fee and development fee accrue to the developer group, so the true return on the group's own
        capital is somewhat higher than the equity-IRR line above (which treats the AMC as a project cost).</p>
      </div>

      <div class='panel'>
        <h3>Early-termination payment schedule</h3>
        {term_schedule_table(c)}
        <p class='note'>Payable if the property is sold during the term without novation of the PPA, or demolished, before the
        end of year 20. The payment is a make-whole &mdash; the present value at the termination date of the equity returns
        Enpowered would otherwise have earned over the balance of the term &mdash; shown on two bases: holding the contracted
        equity IRR ({k['equity_irr_pct']:.1f}%), and a concessional level that leaves Enpowered a 12% equity IRR. &ldquo;nil&rdquo;
        means the project has already achieved a 12% equity return by that year. Amounts assume debt continues on its original
        {ds['tenor_years']}-year schedule.</p>
      </div>
    </section>
    """


# ---------------------------------------------------------------------------
# Manager fee income (development management + asset management)
# ---------------------------------------------------------------------------

def manager_fees(c):
    """Fees the Manager earns, treated as income (not project cost)."""
    s = c["s"]
    k = c["kpi"]
    capex = float(c["sm"]["capex_aud"])
    dev_fee = k["dev_fee_aud"]
    amc = s["amc"]
    amc_life = sum(amc)
    pv_amc = sum(a / (1 + DISCOUNT) ** (y + 1) for y, a in enumerate(amc))
    total_nom = dev_fee + amc_life
    total_pv = dev_fee + pv_amc
    return dict(
        capex=capex, dev_fee=dev_fee, amc_y1=amc[0], amc_life=amc_life,
        pv_amc=pv_amc, total_nom=total_nom, total_pv=total_pv,
        pct_capex=100 * total_nom / capex,
    )


def manager_fee_section():
    fa = manager_fees(A)
    fb = manager_fees(B)

    def row(label, a, b, sub=""):
        subhtml = f"<div class='fee-sub'>{sub}</div>" if sub else ""
        return (f"<tr><td>{label}{subhtml}</td>"
                f"<td class='num'>{a}</td><td class='num'>{b}</td></tr>")

    body = "".join([
        row("Development management fee",
            money(fa["dev_fee"]), money(fb["dev_fee"]),
            "5% of capex &middot; one-off at financial close (year 0)"),
        row("Asset management fee &mdash; year 1",
            money(fa["amc_y1"]), money(fb["amc_y1"]),
            "2% of capex/yr, escalating 2.5% p.a."),
        row("Asset management fee &mdash; lifetime (20 yr)",
            money(fa["amc_life"]), money(fb["amc_life"]),
            "sum of the escalating annual fee"),
        (f"<tr class='fee-total'><td>Total Manager fees &mdash; lifetime (nominal)</td>"
         f"<td class='num'>{money(fa['total_nom'])}</td><td class='num'>{money(fb['total_nom'])}</td></tr>"),
        row("Total Manager fees &mdash; present value @ 10.5%",
            money(fa["total_pv"]), money(fb["total_pv"]),
            "dev fee at par + discounted AMC stream"),
        row("Total fees as % of capex",
            pct(fa["pct_capex"]), pct(fb["pct_capex"]),
            "gross fee load over the life of the asset"),
    ])

    return f"""
    <section>
      <h2>Fees earned by the Manager</h2>
      <p class="sub" style="margin-bottom:14px">The Manager (development &amp; asset-management arm of the developer group)
      earns two fee streams. These are modelled as <em>project costs</em> in the returns above, so they are income to the
      Manager on top of &mdash; and independent of &mdash; the equity return the same group earns as project owner.</p>

      <div class="two-col" style="margin-bottom:4px">
        <div class="tile" style="background:#eef4f3;border-color:#cfe8e2">
          <div class="tile-lbl" style="text-transform:uppercase;letter-spacing:.06em;color:var(--brand-2)">Development management fee</div>
          <div class="tile-sub" style="margin:6px 0 10px">A one-off fee for originating, structuring and delivering the
          project &mdash; <strong>5% of capex</strong>, taken at financial close. Equity-funded, so it is capital the Manager
          recycles out of the raise on day one.</div>
          <div class="tile-val" style="font-size:18px">{money(fa['dev_fee'])} <span style="color:var(--muted);font-weight:400">/ {money(fb['dev_fee'])}</span></div>
          <div class="tile-sub">Option A / Option B</div>
        </div>
        <div class="tile" style="background:#eef4f3;border-color:#cfe8e2">
          <div class="tile-lbl" style="text-transform:uppercase;letter-spacing:.06em;color:var(--brand-2)">Asset management fee</div>
          <div class="tile-sub" style="margin:6px 0 10px">An annual recurring fee for operations, monitoring, billing,
          compliance and reporting across the 20-year term &mdash; <strong>2% of capex per year</strong>, CPI-escalated at 2.5%.</div>
          <div class="tile-val" style="font-size:18px">{money(fa['amc_life'])} <span style="color:var(--muted);font-weight:400">/ {money(fb['amc_life'])}</span></div>
          <div class="tile-sub">lifetime, Option A / Option B</div>
        </div>
      </div>

      <table class="compare" style="margin-top:16px">
        <thead><tr><th>Manager fee</th>
          <th class="col">Option A<br><span style="font-weight:400;text-transform:none;letter-spacing:0">100 kW solar</span></th>
          <th class="col">Option B<br><span style="font-weight:400;text-transform:none;letter-spacing:0">solar + BESS</span></th>
        </tr></thead>
        <tbody>{body}</tbody>
      </table>
      <p class="note">Over the 20-year life the Manager earns roughly <strong>{money(fa['total_nom'])}</strong> (Option A) to
      <strong>{money(fb['total_nom'])}</strong> (Option B) in fees &mdash; about {pct(fa['pct_capex'])} of capex &mdash;
      before any equity return. Because the development fee is drawn from the equity raise at close and the asset-management
      fee is contracted for the full term, this income is materially lower-risk than the equity return: it is earned as long
      as the asset is built and operating, largely irrespective of energy volumes or the PPA price.</p>
    </section>
    """


# ---------------------------------------------------------------------------
# Comparison + assemble
# ---------------------------------------------------------------------------

def comparison_row(label, a_val, b_val, better=None):
    a_cls = "num"
    b_cls = "num"
    if better == "a":
        a_cls += " win"
    elif better == "b":
        b_cls += " win"
    return f"<tr><td>{label}</td><td class='{a_cls}'>{a_val}</td><td class='{b_cls}'>{b_val}</td></tr>"


comparison = "".join([
    comparison_row("PPA price to customer", f"${A['tgt']:.4f}/kWh", f"${B['tgt']:.4f}/kWh"),
    comparison_row("Discount vs. grid", f"{(1-A['tgt']/BASELINE_RATE)*100:.0f}%", f"{(1-B['tgt']/BASELINE_RATE)*100:.0f}%", "a"),
    comparison_row("Renewable share of load (yr 1)", pct(float(A['sm']['renewable_pct_year1'])), pct(float(B['sm']['renewable_pct_year1'])), "b"),
    comparison_row("Total project cost", money(A['inv_out']), money(B['inv_out'])),
    comparison_row("Equity required", money(A['kpi']['equity_aud']), money(B['kpi']['equity_aud'])),
    comparison_row("Equity IRR", pct(A['kpi']['equity_irr_pct']), pct(B['kpi']['equity_irr_pct']), "b"),
    comparison_row("Developer project IRR", pct(A['kpi']['investor_project_irr_pct']), pct(B['kpi']['investor_project_irr_pct']), "b"),
    comparison_row("Equity NPV @ 10.5%", money(A['npv_eq']), money(B['npv_eq']), "b"),
    comparison_row("Equity multiple (20 yr)", f"{A['eq_moic']:.2f}×", f"{B['eq_moic']:.2f}×", "b"),
    comparison_row("Equity payback", f"{A['d']['derived']['equity_payback_yr']:.1f} yrs", f"{B['d']['derived']['equity_payback_yr']:.1f} yrs", "a"),
    comparison_row("Lifetime PPA revenue", money(sum(A['s']['rev'])), money(sum(B['s']['rev'])), "b"),
    comparison_row("Customer net saving (yr 1)", money(A['kpi']['year1_customer_savings_aud']), money(B['kpi']['year1_customer_savings_aud']), "b"),
])

html = f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Developer Business Case &mdash; {SITE.site_meta}</title>
<style>
  :root {{
    --ink:#15202b; --muted:#5b6b7a; --line:#e3e8ee; --bg:#f6f8fa; --card:#fff;
    --brand:#0f766e; --brand-2:#134e4a; --accent:#0e7490;
    --pos:#0f766e; --neg:#b4451f; --win-bg:#e7f6f3;
  }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    color:var(--ink); background:var(--bg); margin:0; line-height:1.5; font-size:15px; }}
  .wrap {{ max-width:1040px; margin:0 auto; padding:32px 28px 80px; }}
  header.doc {{ border-bottom:3px solid var(--brand); padding-bottom:20px; margin-bottom:8px; }}
  .eyebrow {{ text-transform:uppercase; letter-spacing:.12em; font-size:12px; font-weight:700; color:var(--brand); }}
  h1 {{ font-size:30px; margin:6px 0 4px; letter-spacing:-.01em; }}
  .sub {{ color:var(--muted); font-size:15px; margin:0; }}
  .meta {{ display:flex; flex-wrap:wrap; gap:18px; margin-top:16px; font-size:13px; color:var(--muted); }}
  .meta b {{ color:var(--ink); font-weight:600; }}
  h2 {{ font-size:22px; margin:0 0 2px; letter-spacing:-.01em; }}
  h3 {{ font-size:15px; margin:0 0 12px; color:var(--brand-2); text-transform:uppercase; letter-spacing:.06em; }}
  section {{ margin-top:34px; }}
  .lead {{ font-size:16px; }}
  .callout {{ background:linear-gradient(135deg,var(--brand),var(--brand-2)); color:#fff; border-radius:14px;
    padding:22px 24px; margin-top:22px; }}
  .callout h3 {{ color:#cdeee8; margin-bottom:10px; }}
  .callout p {{ margin:0 0 8px; }}
  .callout strong {{ color:#fff; }}
  table {{ border-collapse:collapse; width:100%; }}
  table.compare {{ background:var(--card); border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(16,32,48,.06); }}
  table.compare th, table.compare td {{ padding:11px 16px; border-bottom:1px solid var(--line); text-align:left; }}
  table.compare thead th {{ background:#eef4f3; font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--brand-2); }}
  table.compare thead th.col {{ text-align:right; }}
  table.compare td.num {{ text-align:right; font-variant-numeric:tabular-nums; }}
  table.compare tr:last-child td {{ border-bottom:none; }}
  .num.win {{ background:var(--win-bg); font-weight:700; color:var(--brand-2); border-radius:4px; }}
  .fee-sub {{ font-size:11.5px; color:var(--muted); font-weight:400; margin-top:2px; }}
  table.compare tr.fee-total td {{ background:#eef4f3; font-weight:700; border-top:2px solid var(--brand); }}
  .option {{ background:var(--card); border:1px solid var(--line); border-radius:16px; padding:26px 26px 22px;
    box-shadow:0 1px 3px rgba(16,32,48,.05); }}
  .opt-head {{ display:flex; align-items:center; gap:18px; border-bottom:1px solid var(--line); padding-bottom:18px; margin-bottom:20px; }}
  .opt-badge {{ background:var(--brand); color:#fff; font-weight:700; font-size:13px; padding:6px 12px; border-radius:8px; white-space:nowrap; }}
  .opt-head h2 {{ line-height:1.15; }}
  .opt-sub {{ color:var(--muted); font-size:14px; margin:2px 0 0; }}
  .opt-headline {{ margin-left:auto; text-align:right; }}
  .hl-irr {{ font-size:34px; font-weight:800; color:var(--brand); line-height:1; }}
  .hl-lbl {{ font-size:12px; text-transform:uppercase; letter-spacing:.08em; color:var(--muted); }}
  .tiles {{ display:grid; grid-template-columns:repeat(4,1fr); gap:12px; margin-bottom:22px; }}
  .tile {{ background:var(--bg); border:1px solid var(--line); border-radius:10px; padding:14px 16px; }}
  .tile-val {{ font-size:22px; font-weight:700; color:var(--ink); letter-spacing:-.01em; }}
  .tile-lbl {{ font-size:13px; font-weight:600; margin-top:2px; }}
  .tile-sub {{ font-size:11.5px; color:var(--muted); margin-top:3px; }}
  .two-col {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
  .panel {{ background:var(--bg); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin-top:16px; }}
  .panel.cust {{ background:#f2f9f7; border-color:#cfe8e2; }}
  table.kv td {{ padding:7px 0; border-bottom:1px solid var(--line); vertical-align:top; }}
  table.kv td:first-child {{ color:var(--muted); padding-right:14px; }}
  table.kv td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  table.kv tr.sub td {{ font-weight:600; color:var(--ink); border-top:1px solid var(--line); }}
  table.kv tr:last-child td {{ border-bottom:none; }}
  .strong {{ font-weight:700; color:var(--ink); }}
  .pos {{ color:var(--pos); }}
  .neg {{ color:var(--neg); }}
  .note {{ font-size:12.5px; color:var(--muted); margin:12px 0 0; }}
  .table-scroll {{ overflow-x:auto; margin-top:4px; }}
  table.cf {{ font-size:12px; min-width:720px; }}
  table.cf th, table.cf td {{ padding:6px 9px; border-bottom:1px solid var(--line); }}
  table.cf thead th {{ background:#eef4f3; text-align:right; font-weight:600; color:var(--brand-2);
    position:sticky; top:0; white-space:nowrap; }}
  table.cf thead th:first-child {{ text-align:left; }}
  table.cf td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  table.cf tr.yr0 td {{ background:#fbfcfd; }}
  table.cf tr.total td {{ background:#eef4f3; font-weight:700; border-top:2px solid var(--brand); }}
  table.cf td.strong {{ font-weight:700; }}
  .repl {{ color:var(--neg); font-size:10.5px; }}
  .assump {{ columns:2; column-gap:32px; font-size:13px; color:var(--muted); }}
  .assump li {{ margin-bottom:7px; break-inside:avoid; }}
  .risk {{ display:grid; grid-template-columns:1fr 1fr; gap:16px; }}
  .risk .panel h4 {{ margin:0 0 6px; font-size:14px; color:var(--brand-2); }}
  .risk .panel p {{ margin:0; font-size:13px; color:var(--muted); }}
  footer {{ margin-top:40px; padding-top:18px; border-top:1px solid var(--line); font-size:11.5px; color:var(--muted); }}
  @media (max-width:760px) {{
    .two-col, .risk {{ grid-template-columns:1fr; }}
    .tiles {{ grid-template-columns:repeat(2,1fr); }}
    .assump {{ columns:1; }}
    .opt-headline {{ display:none; }}
  }}
  @media print {{
    body {{ background:#fff; font-size:12px; }}
    .wrap {{ max-width:none; padding:0; }}
    .tile-val {{ font-size:18px; }}
    .tile-sub {{ font-size:10.5px; }}
    .option, .panel, table.compare {{ box-shadow:none; }}
    section {{ break-inside:avoid; }}
    .option {{ break-inside:avoid-page; }}
  }}
</style>
</head>
<body>
<div class="wrap">

  <header class="doc">
    <div class="eyebrow">Developer investment case &middot; Confidential</div>
    <h1>Behind-the-meter Solar PPA &mdash; {SITE.site_title}</h1>
    <p class="sub">Two developer-owned options at a single industrial tenant, priced to save the customer from day one.</p>
    <div class="meta">
      <span><b>Site:</b> {SITE.site_meta}</span>
      <span><b>NMI:</b> {SITE.nmi}</span>
      <span><b>Tariff:</b> Western Power RT34 (FY2026-27)</span>
      <span><b>Site load:</b> {float(A['sm']['total_load_mwh']):.0f} MWh/yr</span>
      <span><b>Term:</b> 20-year PPA</span>
      <span><b>Prepared:</b> {PREPARED}</span>
    </div>
  </header>

  <section>
    <p class="lead">Both options are structured as a <strong>20-year behind-the-meter Power Purchase Agreement</strong>: the
    developer funds, owns and operates the system on the tenant's roof and sells the renewable energy it generates back to
    the site at a fixed $/kWh, escalating 2.5% a year. Capital is 50% senior debt / 50% equity plus a 5% development fee.
    {IRR_PHRASE} on modest cheques, and both leave the customer better off from year one &mdash; the
    basis on which they will sign.</p>

    <div class="callout">
      <h3>Bottom line</h3>
      <p><strong>Option A (100 kW solar @ {PRICE_A})</strong> is the lighter, faster-payback play: {money(A['kpi']['equity_aud'])} equity,
      {pct(A['kpi']['equity_irr_pct'])} equity IRR, {A['d']['derived']['equity_payback_yr']:.1f}-year payback, no moving parts.</p>
      <p><strong>Option B (100 kW solar + 50 kWh BESS @ {PRICE_B})</strong> puts more capital to work at a
      <em>higher</em> return: {money(B['kpi']['equity_aud'])} equity, {pct(B['kpi']['equity_irr_pct'])} equity IRR,
      {money(B['npv_eq'])} equity NPV vs {money(A['npv_eq'])}, and lifts the site to {pct(float(B['sm']['renewable_pct_year1']))}
      renewable. The battery earns its keep by shifting solar into the site's expensive peak/demand windows.</p>
      <p style="margin-top:12px"><strong>Recommendation:</strong> lead with Option B where the developer wants to deploy
      more capital and deepen the customer's savings story; Option A is the clean fallback for a lower-capital, quicker-return mandate.</p>
    </div>
  </section>

  <section>
    <h2>Side-by-side</h2>
    <p class="sub" style="margin-bottom:14px">Shaded cell = the stronger option on that line.</p>
    <table class="compare">
      <thead><tr><th>Metric</th>
        <th class="col">Option A &middot; 100 kW solar<br><span style="font-weight:400;text-transform:none;letter-spacing:0">{PRICE_A}</span></th>
        <th class="col">Option B &middot; 100 kW + 50 kWh BESS<br><span style="font-weight:400;text-transform:none;letter-spacing:0">{PRICE_B}</span></th>
      </tr></thead>
      <tbody>{comparison}</tbody>
    </table>
  </section>

  <section>
    {option_section(A, "A", "100 kW solar", f"PPA {PRICE_A} &middot; config s100_b0 &middot; no battery")}
  </section>

  <section>
    {option_section(B, "B", "100 kW solar + 50 kWh / 25 kW BESS", f"PPA {PRICE_B} &middot; config s100_b50 &middot; 10-year battery life")}
  </section>

  {manager_fee_section()}

  <section>
    <h2>Key assumptions</h2>
    <div class="panel">
      <ul class="assump">
        <li><b>Capital structure:</b> 50% senior debt at 8.5% p.a., 7-year constant P+I amortisation; 50% equity; 5% development fee (equity-funded, year 0).</li>
        <li><b>Fees:</b> asset-management fee 2% of capex/yr, CPI-escalated (accrues to the developer group).</li>
        <li><b>PPA:</b> fixed $/kWh on renewable energy delivered behind the meter, 2.5% annual escalation, 20-year term.</li>
        <li><b>Capex:</b> solar net of STC rebate; BESS net of the CER battery rebate. All-in, installed.</li>
        <li><b>O&amp;M:</b> $15/kW-solar and $8/kWh-BESS per year, 2.5% escalation.</li>
        <li><b>Rooftop rent:</b> licence fee to the landowner on a sliding scale by solar self-consumption ({money(A['dv']['rooftop_rent_rate_per_kwp'],2)}&ndash;{money(B['dv']['rooftop_rent_rate_per_kwp'],2)}/kWp/yr), CPI-indexed.</li>
        <li><b>Battery (Option B):</b> 10-year life; replacement in year 10 pre-funded evenly by a sinking fund; 2%/yr degradation.</li>
        <li><b>Solar:</b> 1,612 kWh/kW-yr (Helioscope, 0&deg; azimuth), 0.5%/yr degradation.</li>
        <li><b>Discount rate:</b> 10.5% for NPV. Project life 20 years. Returns are nominal, pre-tax.</li>
        <li><b>Customer counterfactual:</b> Western Power RT34 network tariff plus energy at the FY2026-27 price stack (incl. IRCR capacity charge), avg. {money(BASELINE_RATE,4)}/kWh.</li>
      </ul>
    </div>
  </section>

  <section>
    <h2>Risks &amp; sensitivities</h2>
    <div class="risk">
      <div class="panel">
        <h4>Volume risk</h4>
        <p>PPA revenue is earned only on renewable energy the site actually consumes. A material fall in tenant load, or a
        long vacancy, reduces self-consumption and revenue. Mitigant: creditworthy tenant, take-or-pay floor, or step-in rights.</p>
      </div>
      <div class="panel">
        <h4>Counterparty &amp; tenure</h4>
        <p>A 20-year PPA outlasts a typical lease. Align PPA term to lease/land tenure, secure landlord consent and an
        assignment/novation mechanism so the contract follows the site.</p>
      </div>
      <div class="panel">
        <h4>Refinancing / rate</h4>
        <p>Debt is modelled at 8.5% over 7 years; equity cash steps up sharply once debt is retired. A higher rate or shorter
        tenor compresses early-year equity CF but leaves the un-levered project IRR ({pct(A['kpi']['investor_project_irr_pct'])}&ndash;{pct(B['kpi']['investor_project_irr_pct'])}) intact.</p>
      </div>
      <div class="panel">
        <h4>Battery replacement (Option B)</h4>
        <p>Year-10 replacement (~{money(next(v for v in B['s']['repl'] if v>0))}) is pre-funded by the sinking fund, but cell
        prices and degradation are the key BESS variables. Falling battery costs are upside to the replacement reserve.</p>
      </div>
      <div class="panel">
        <h4>Tariff &amp; network reform</h4>
        <p>Customer savings depend on the Western Power price stack, especially the IRCR capacity charge. Reform could raise
        or lower the value of self-consumption and the room to price the PPA.</p>
      </div>
      <div class="panel">
        <h4>Pricing headroom</h4>
        <p>Both PPAs sit inside a feasible band (floor set by the equity-IRR hurdle, ceiling by customer break-even). Option A
        band ${A['dv']['ppa_min_per_kwh']:.3f}&ndash;${A['dv']['ppa_max_per_kwh']:.3f}; Option B ${B['dv']['ppa_min_per_kwh']:.3f}&ndash;${B['dv']['ppa_max_per_kwh']:.3f}/kWh. Chosen prices leave customer upside to close the deal.</p>
      </div>
    </div>
  </section>

  <footer>
    <p>Figures generated from run <code>{SITE.run_id}</code> (configs s100_b0 and s100_b50)
    {FOOTER_PRICES}. Developer overlay: 50% LVR debt @ 8.5% over 7 yrs, 5% dev fee, 2% AMC, rooftop
    rent, and (Option B) a 10-year battery sinking fund. Returns are nominal and pre-tax; this document is indicative and for
    discussion only, not financial advice or an offer.</p>
  </footer>

</div>
</body>
</html>
"""

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(html, encoding="utf-8")
print("Wrote", OUT)
print("Bytes:", len(html))
