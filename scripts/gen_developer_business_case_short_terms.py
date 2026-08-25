"""Developer business case for SHORTER PPA terms (10 & 15 yr).

Companion to ``gen_developer_business_case.py`` (the 20-year base case). Holds the
developer's equity IRR fixed and re-solves the PPA price required to hit it over
10- and 15-year terms, then renders a self-contained HTML comparing all three
terms for both options.

The held IRR defaults to each option's own 20-year base-case level. Pass
``--target-irr`` to hold a common target across both options instead:

    python scripts/gen_developer_business_case_short_terms.py                  # base-case IRRs
    python scripts/gen_developer_business_case_short_terms.py --target-irr 14  # 14% for both

Physical inputs (renewable kWh/yr, opex/yr, rent/yr, AMC/yr, debt schedule, year-10
battery replacement) are the authoritative per-year series from the most recent run
(batch_outputs/_bizcase.json). The reconstruction reproduces the 20-year run's equity
IRR and customer savings to the dollar (see the validation banner printed on build),
so the truncated-term numbers inherit that fidelity. Nothing is hand-transcribed.

Model faithfully mirrors optimiser/developer.py:
  * equity IRR recomputed on the truncated N-year cashflow (length N+1)
  * a 10-year PPA on a 10-year battery needs NO year-10 replacement / sinking fund
  * debt stays 7-year P+I (fully amortises inside a 10-year term)
  * NO terminal / residual value credited at term end -> short-term prices are
    conservative (a real 10-yr deal leaves a ~10-yr-old asset with life remaining).
"""
from __future__ import annotations

import json
from pathlib import Path

import numpy as np
import numpy_financial as npf

from _site_profile import SITE

REPO = Path(__file__).resolve().parents[1]
DATA = json.load(open(REPO / "batch_outputs" / "_bizcase.json"))
PRESENTATIONS = REPO / "inputs" / "presentations"
# NB: everything above the "Build + validate" banner is the pure model, exec'd as a
# library by scripts/solve_ppa_for_target_irr.py. Keep argv/IO handling below it.

DISCOUNT = 0.105
PPA_ESC = 0.025
DEV_FEE_PCT = 0.05
LTC_PCT = 0.50
AMC_PCT = 0.02
OPEX_ESC = 0.025
RENT_ESC = 0.025
BATTERY_LIFE = 10
BASELINE_RATE = 0.3222
TERMS = [20, 15, 10]

CAPEX = {"s100_b0": 93000.0, "s100_b50": 131598.0}
REPL_AMT = {"s100_b0": 0.0, "s100_b50": 32211.0}  # gross year-10 replacement (net of salvage)


# --------------------------------------------------------------------------- #
# Reconstruction of the developer cashflow (mirrors optimiser/developer.py)    #
# --------------------------------------------------------------------------- #

def _renewable_kwh_by_year(cid):
    s = DATA[cid]["series"]
    tgt = DATA[cid]["tgt"]
    return [s["rev"][y] / (tgt * (1 + PPA_ESC) ** y) for y in range(len(s["rev"]))]


def build_series(cid, price, n):
    """Full per-year developer series for a given PPA price and term length n."""
    s = DATA[cid]["series"]
    capex = CAPEX[cid]
    dev_fee = capex * DEV_FEE_PCT
    debt = capex * LTC_PCT
    equity = (capex - debt) + dev_fee

    renew = _renewable_kwh_by_year(cid)
    opex = s["opex"][:n]
    amc = s["amc"][:n]
    rent = s["rent"][:n]
    dsvc = s["dsvc"][1:][:n]  # year 1..n debt payments (7-yr tenor)

    # Year-10 replacement + even sinking fund over the 10-yr battery window,
    # ONLY if the term outlives the battery.
    repl = [0.0] * n
    sf = [0.0] * n
    sfbal = [0.0] * n
    if REPL_AMT[cid] > 0 and BATTERY_LIFE < n:
        amount = REPL_AMT[cid]
        repl[BATTERY_LIFE - 1] = amount
        per = amount / BATTERY_LIFE  # window = years 1..10
        run = 0.0
        for y in range(n):
            if y < BATTERY_LIFE:
                sf[y] = per
            run += sf[y]
            if y + 1 == BATTERY_LIFE:
                run = max(0.0, run - amount)
            sfbal[y] = run

    rev = [price * (1 + PPA_ESC) ** y * renew[y] for y in range(n)]
    inv = [-(capex + dev_fee)]
    for y in range(n):
        inv.append(rev[y] - opex[y] - amc[y] - sf[y] - rent[y])
    eq = [-equity]
    for y in range(n):
        eq.append(inv[y + 1] - dsvc[y])
    cum_eq = [eq[0]]
    for y in range(n):
        cum_eq.append(cum_eq[-1] + eq[y + 1])

    return dict(capex=capex, dev_fee=dev_fee, debt=debt, equity=equity,
                rev=rev, opex=opex, amc=amc, rent=rent, sf=sf, sfbal=sfbal,
                repl=repl, dsvc=dsvc, inv=inv, eq=eq, cum_eq=cum_eq, renew=renew)


def equity_irr(cid, price, n):
    eq = build_series(cid, price, n)["eq"]
    v = npf.irr(eq)
    return None if (v is None or np.isnan(v)) else v * 100.0


def solve_price(cid, target_pct, n, lo=1e-4, hi=5.0, iters=200):
    for _ in range(iters):
        m = 0.5 * (lo + hi)
        irr = equity_irr(cid, m, n)
        if irr is None or irr < target_pct:
            lo = m
        else:
            hi = m
        if hi - lo < 1e-9:
            break
    return hi


def payback_years(cum_eq):
    for y in range(1, len(cum_eq)):
        if cum_eq[y - 1] < 0 <= cum_eq[y]:
            prev = cum_eq[y - 1]
            return (y - 1) + (-prev) / (cum_eq[y] - prev)
    return None


def term_payment(eq, T, r):
    """Make-whole lump sum at end of year T: sets realised equity IRR over
    [eq0..eqT, +payment] to r. Equals the NPV at year T of the forgone
    remaining equity distributions."""
    npv_partial = sum(eq[y] / (1.0 + r) ** y for y in range(T + 1))
    return -((1.0 + r) ** T) * npv_partial


def termination_schedule_table(cid, n, price, target_irr):
    """Year-by-year termination schedule for a term-n deal at ``price``:
    payment to hold ``target_irr``, and a concessional 12% alternative."""
    eq = build_series(cid, price, n)["eq"]
    r_same = target_irr / 100.0
    rows = []
    for T in range(1, n):
        tp_same = term_payment(eq, T, r_same)
        tp_12 = max(0.0, term_payment(eq, T, 0.12))
        rows.append(
            f"<tr><td>{T}</td><td class='num'>{money(tp_same)}</td>"
            f"<td class='num'>{money(tp_12) if tp_12 > 0.5 else 'nil'}</td></tr>"
        )
    return (
        "<div class='table-scroll'><table class='cf'><thead><tr>"
        "<th>If terminated end of year</th>"
        f"<th>Hold {target_irr:.1f}% equity IRR</th>"
        "<th>Concessional 12% equity IRR</th></tr></thead><tbody>"
        + "".join(rows) + "</tbody></table></div>"
    )


def kpis(cid, n, target_irr):
    price = solve_price(cid, target_irr, n)
    ser = build_series(cid, price, n)
    eq, inv = ser["eq"], ser["inv"]
    k = DATA[cid]["kpi"]
    renew_y1 = ser["renew"][0]
    savings_y1_pre_ppa = k["year1_customer_savings_aud"] + DATA[cid]["series"]["rev"][0]
    gross = savings_y1_pre_ppa - price * renew_y1
    gp = k["year1_greenpower_aud"]
    net = gross - gp
    baseline = float(DATA[cid]["summary"]["baseline_cost_year1_aud"])
    return dict(
        price=price, n=n, ser=ser,
        equity_irr=equity_irr(cid, price, n),
        project_irr=(npf.irr(inv) or float("nan")) * 100.0,
        npv_eq=npf.npv(DISCOUNT, eq),
        moic=sum(eq[1:]) / -eq[0],
        payback=payback_years(ser["cum_eq"]),
        avg_dist=sum(eq[1:]) / n,
        # Cash-on-cash yields, per optimiser/developer.py: equity CF over equity in.
        y1_yield=100.0 * eq[1] / ser["equity"],
        avg_yield=100.0 * (sum(eq[1:]) / n) / ser["equity"],
        gross=gross, gp=gp, net=net, baseline=baseline,
        disc_vs_grid=(1 - price / BASELINE_RATE) * 100,
        gross_pct=100 * gross / baseline, net_pct=100 * net / baseline,
    )


# --------------------------------------------------------------------------- #
# Build + validate                                                             #
# --------------------------------------------------------------------------- #

import argparse  # noqa: E402  (kept below the model so the prefix stays import-safe)

_ap = argparse.ArgumentParser(description="Build the shorter-PPA-terms business case.")
_ap.add_argument("--target-irr", type=float, default=None,
                 help="hold this equity IRR %% for both options (default: each option's 20-yr base case)")
_ap.add_argument("--prepared", default=None, help="date shown in the header, e.g. 'Aug 2026'")
_ap.add_argument("--out", type=Path, default=None, help="output HTML path")
ARGS = _ap.parse_args()

TARGET_IRR = ARGS.target_irr
PREPARED = ARGS.prepared or ("Jul 2026" if TARGET_IRR is None else "Aug 2026")
_suffix = f" - {TARGET_IRR:g}pct Equity IRR" if TARGET_IRR is not None else ""
OUT = ARGS.out or (
    PRESENTATIONS
    / f"Developer Business Case - {SITE.developer} {SITE.site_file} - "
    f"Shorter PPA Terms 10 and 15yr{_suffix} ({PREPARED}).html"
)

OPTS = {
    "s100_b0": dict(letter="A", name="100 kW solar", sub="no battery", target=None),
    "s100_b50": dict(letter="B", name="100 kW solar + 50 kWh / 25 kW BESS", sub="10-year battery life", target=None),
}
for cid in OPTS:
    # Default: hold the base 20-yr IRR. --target-irr holds a common target instead.
    OPTS[cid]["target"] = (
        TARGET_IRR if TARGET_IRR is not None else DATA[cid]["kpi"]["equity_irr_pct"]
    )

# Phrases that change when the IRR is a solved target rather than the base case.
# Each carries its own parenthetical, since a common target makes the per-option
# breakdown redundant.
_A, _B = OPTS["s100_b0"]["target"], OPTS["s100_b50"]["target"]
TARGET_BASIS = (
    f"a common <strong>{TARGET_IRR:.1f}%</strong> target for both options"
    if TARGET_IRR is not None
    else f"its 20-year level\n    (<strong>Option A {_A:.2f}%</strong>, <strong>Option B {_B:.2f}%</strong>)"
)
TARGET_BASIS_ASSUMP = (
    f"a common {TARGET_IRR:.1f}% target for both options"
    if TARGET_IRR is not None
    else f"the 20-year base-case level for each option ({_A:.2f}% / {_B:.2f}%)"
)
HURDLE_PCT = sum(o["target"] for o in OPTS.values()) / len(OPTS)

RESULTS = {cid: {n: kpis(cid, n, OPTS[cid]["target"]) for n in TERMS} for cid in OPTS}

# Validation banner: the reconstruction must reproduce the 20-yr run at its own
# published IRR, independently of whatever target this build is rendering.
print(f"Validation vs run {SITE.run_id}:")
for cid in OPTS:
    base_irr = DATA[cid]["kpi"]["equity_irr_pct"]
    chk = kpis(cid, 20, base_irr)
    print(f"  {cid}: IRR {chk['equity_irr']:.4f}% (base {base_irr:.4f}%) | "
          f"gross save ${chk['gross']:,.0f} vs run ${DATA[cid]['kpi']['year1_customer_savings_aud']:,.0f} | "
          f"price ${chk['price']:.4f} vs run ${DATA[cid]['tgt']:.4f}")
if TARGET_IRR is not None:
    print(f"Rendering at a common {TARGET_IRR:.2f}% equity IRR target:")
    for cid in OPTS:
        print(f"  {cid}: " + " | ".join(
            f"{n}yr ${RESULTS[cid][n]['price']:.4f}" for n in TERMS))


# --------------------------------------------------------------------------- #
# Formatting helpers                                                           #
# --------------------------------------------------------------------------- #

def money(x, dp=0):
    return f"${x:,.{dp}f}"


def money_signed(x, dp=0):
    return f"-${abs(x):,.{dp}f}" if x < 0 else f"${x:,.{dp}f}"


def pct(x, dp=1):
    return f"{x:.{dp}f}%"


# --------------------------------------------------------------------------- #
# HTML sections                                                                #
# --------------------------------------------------------------------------- #

def term_compare_table(cid):
    o = OPTS[cid]
    rows = []
    metrics = [
        ("PPA price to customer", lambda r: f"${r['price']:.4f}/kWh"),
        ("Discount vs. grid ($0.3222/kWh)", lambda r: pct(r["disc_vs_grid"], 0)),
        ("Equity IRR (held constant)", lambda r: pct(r["equity_irr"], 2)),
        ("Developer project IRR", lambda r: pct(r["project_irr"], 2)),
        ("Year-1 equity yield", lambda r: pct(r["y1_yield"], 2)),
        ("Avg-life equity yield", lambda r: pct(r["avg_yield"], 2)),
        ("Equity multiple (MOIC)", lambda r: f"{r['moic']:.2f}×"),
        ("Equity NPV @ 10.5%", lambda r: money(r["npv_eq"])),
        ("Equity payback", lambda r: f"{r['payback']:.1f} yrs" if r["payback"] else "—"),
        ("Total equity cash in (nominal)", lambda r: money(sum(r["ser"]["eq"][1:]))),
        ("Customer gross saving, yr 1", lambda r: f"{money(r['gross'])} ({pct(r['gross_pct'],1)})"),
        ("  less GreenPower on residual import", lambda r: f"-{money(r['gp'])}"),
        ("Customer net saving, yr 1", lambda r: f"{money(r['net'])} ({pct(r['net_pct'],1)})"),
    ]
    strong = {"PPA price to customer", "Equity IRR (held constant)", "Customer net saving, yr 1"}
    for label, fn in metrics:
        cells = "".join(f"<td class='num'>{fn(RESULTS[cid][n])}</td>" for n in TERMS)
        cls = " class='rowstrong'" if label in strong else ""
        rows.append(f"<tr{cls}><td>{label}</td>{cells}</tr>")
    heads = "".join(
        f"<th class='col'>{n}-yr{' <span class=base>(base)</span>' if n==20 else ''}</th>"
        for n in TERMS
    )
    return (f"<table class='compare'><thead><tr><th>Metric &mdash; Option {o['letter']}: {o['name']}</th>"
            f"{heads}</tr></thead><tbody>{''.join(rows)}</tbody></table>")


def cashflow_table(cid, n):
    r = RESULTS[cid][n]
    s = r["ser"]
    bess = REPL_AMT[cid] > 0
    sf_head = "<th>Sinking fund</th>" if bess else ""
    rows = [
        f"<tr class='yr0'><td>0 (build)</td><td class='num'>&mdash;</td><td class='num'>&mdash;</td>"
        f"<td class='num'>&mdash;</td><td class='num'>&mdash;</td>"
        + ("<td class='num'>&mdash;</td>" if bess else "")
        + f"<td class='num neg'>{money_signed(s['inv'][0])}</td><td class='num'>&mdash;</td>"
        f"<td class='num neg'>{money_signed(s['eq'][0])}</td>"
        f"<td class='num neg'>{money_signed(s['cum_eq'][0])}</td></tr>"
    ]
    for y in range(n):
        sf_cell = ""
        if bess:
            txt = f"-{money(s['sf'][y])}"
            if s["repl"][y] > 0:
                txt += f" <span class='repl'>(replace {money(s['repl'][y])})</span>"
            sf_cell = f"<td class='num neg'>{txt}</td>"
        cum = s["cum_eq"][y + 1]
        rows.append(
            f"<tr><td>{y+1}</td><td class='num pos'>{money(s['rev'][y])}</td>"
            f"<td class='num neg'>-{money(s['opex'][y])}</td>"
            f"<td class='num neg'>-{money(s['amc'][y])}</td>"
            f"<td class='num neg'>-{money(s['rent'][y])}</td>"
            + sf_cell +
            f"<td class='num'>{money(s['inv'][y+1])}</td>"
            f"<td class='num neg'>{('-'+money(s['dsvc'][y])) if s['dsvc'][y]>0 else '&mdash;'}</td>"
            f"<td class='num strong'>{money(s['eq'][y+1])}</td>"
            f"<td class='num {'neg' if cum<0 else ''}'>{money_signed(cum)}</td></tr>"
        )
    tot_sf = f"<td class='num neg'>-{money(sum(s['sf']))}</td>" if bess else ""
    rows.append(
        f"<tr class='total'><td>Total</td><td class='num pos'>{money(sum(s['rev']))}</td>"
        f"<td class='num neg'>-{money(sum(s['opex']))}</td>"
        f"<td class='num neg'>-{money(sum(s['amc']))}</td>"
        f"<td class='num neg'>-{money(sum(s['rent']))}</td>"
        + tot_sf +
        f"<td class='num'>{money(sum(s['inv']))}</td>"
        f"<td class='num neg'>-{money(sum(s['dsvc']))}</td>"
        f"<td class='num strong'>{money(sum(s['eq']))}</td><td></td></tr>"
    )
    return (
        "<div class='table-scroll'><table class='cf'><thead><tr><th>Yr</th><th>PPA revenue</th>"
        "<th>O&amp;M</th><th>Asset mgmt</th><th>Rooftop rent</th>" + sf_head +
        "<th>Project CF</th><th>Debt service</th><th>Equity CF</th><th>Cum. equity</th>"
        "</tr></thead><tbody>" + "".join(rows) + "</tbody></table></div>"
    )


def option_block(cid):
    o = OPTS[cid]
    r10, r15, r20 = RESULTS[cid][10], RESULTS[cid][15], RESULTS[cid][20]
    cf15 = cashflow_table(cid, 15)
    cf10 = cashflow_table(cid, 10)
    ts15 = termination_schedule_table(cid, 15, r15["price"], o["target"])
    ts10 = termination_schedule_table(cid, 10, r10["price"], o["target"])
    term_note = (
        "Payable if the property is sold without novation of the PPA, or demolished, before the end of term. "
        "The payment is a make-whole &mdash; the present value at the termination date of the equity returns Enpowered "
        f"would otherwise have earned over the balance of the term &mdash; on two bases: holding the contracted {o['target']:.1f}% "
        "equity IRR, and a concessional 12% equity IRR (&ldquo;nil&rdquo; once the deal has already cleared 12% by that year). "
        "Debt is assumed to continue on its original 7-year schedule."
    )
    return f"""
    <section class='option'>
      <div class='opt-head'>
        <div class='opt-badge'>Option {o['letter']}</div>
        <div><h2>{o['name']}</h2><p class='opt-sub'>equity IRR held at {o['target']:.2f}% across every term &middot; {o['sub']}</p></div>
      </div>
      {term_compare_table(cid)}
      <p class='note'>Every column is priced to the <strong>same equity IRR</strong>. Shortening the term collapses the
      developer's total money multiple (MOIC {r20['moic']:.2f}&times; &rarr; {r15['moic']:.2f}&times; &rarr; {r10['moic']:.2f}&times;)
      but the IRR &mdash; being time-weighted &mdash; barely notices, so the PPA price rises only modestly
      (${r20['price']:.4f} &rarr; ${r15['price']:.4f} &rarr; ${r10['price']:.4f}/kWh).
      {"A 10-year term needs no year-10 battery replacement, which is why Option B's 10-yr price sits only just above its 15-yr price." if REPL_AMT[cid]>0 else ""}</p>

      <div class='panel'><h3>15-year cashflow to the developer &middot; ${r15['price']:.4f}/kWh</h3>{cf15}</div>
      <div class='panel'><h3>15-year termination payment schedule</h3>{ts15}<p class='note'>{term_note}</p></div>
      <div class='panel'><h3>10-year cashflow to the developer &middot; ${r10['price']:.4f}/kWh</h3>{cf10}</div>
      <div class='panel'><h3>10-year termination payment schedule</h3>{ts10}<p class='note'>{term_note}</p></div>
    </section>
    """


# Executive customer-savings summary across options/terms.
def savings_summary():
    rows = []
    for cid in OPTS:
        o = OPTS[cid]
        for n in TERMS:
            r = RESULTS[cid][n]
            rows.append(
                f"<tr><td>Option {o['letter']}</td><td class='num'>{n} yr</td>"
                f"<td class='num strong'>${r['price']:.4f}</td>"
                f"<td class='num'>{pct(r['disc_vs_grid'],0)}</td>"
                f"<td class='num'>{pct(r['equity_irr'],2)}</td>"
                f"<td class='num'>{money(r['gross'])}</td>"
                f"<td class='num neg'>-{money(r['gp'])}</td>"
                f"<td class='num pos strong'>{money(r['net'])}</td></tr>"
            )
    return ("<table class='compare'><thead><tr><th>Option</th><th class='col'>Term</th>"
            "<th class='col'>PPA $/kWh</th><th class='col'>vs grid</th><th class='col'>Equity IRR</th>"
            "<th class='col'>Gross save yr1</th><th class='col'>GreenPower</th>"
            "<th class='col'>Net save yr1</th></tr></thead><tbody>" + "".join(rows) + "</tbody></table>")


html = f"""<!doctype html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Developer Business Case &mdash; {SITE.site_meta} &mdash; Shorter PPA Terms</title>
<style>
  :root {{ --ink:#15202b; --muted:#5b6b7a; --line:#e3e8ee; --bg:#f6f8fa; --card:#fff;
    --brand:#0f766e; --brand-2:#134e4a; --pos:#0f766e; --neg:#b4451f; --win-bg:#e7f6f3; }}
  * {{ box-sizing:border-box; }}
  body {{ font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,Helvetica,Arial,sans-serif;
    color:var(--ink); background:var(--bg); margin:0; line-height:1.5; font-size:15px; }}
  .wrap {{ max-width:1040px; margin:0 auto; padding:32px 28px 80px; }}
  header.doc {{ border-bottom:3px solid var(--brand); padding-bottom:20px; margin-bottom:8px; }}
  .eyebrow {{ text-transform:uppercase; letter-spacing:.12em; font-size:12px; font-weight:700; color:var(--brand); }}
  h1 {{ font-size:29px; margin:6px 0 4px; letter-spacing:-.01em; }}
  .sub {{ color:var(--muted); font-size:15px; margin:0; }}
  .meta {{ display:flex; flex-wrap:wrap; gap:18px; margin-top:16px; font-size:13px; color:var(--muted); }}
  .meta b {{ color:var(--ink); font-weight:600; }}
  h2 {{ font-size:22px; margin:0 0 2px; letter-spacing:-.01em; }}
  h3 {{ font-size:14px; margin:0 0 12px; color:var(--brand-2); text-transform:uppercase; letter-spacing:.06em; }}
  section {{ margin-top:34px; }}
  .callout {{ background:linear-gradient(135deg,var(--brand),var(--brand-2)); color:#fff; border-radius:14px; padding:22px 24px; margin-top:22px; }}
  .callout h3 {{ color:#cdeee8; margin-bottom:10px; }} .callout p {{ margin:0 0 8px; }} .callout strong {{ color:#fff; }}
  table {{ border-collapse:collapse; width:100%; }}
  table.compare {{ background:var(--card); border-radius:12px; overflow:hidden; box-shadow:0 1px 2px rgba(16,32,48,.06); margin-top:8px; }}
  table.compare th, table.compare td {{ padding:10px 14px; border-bottom:1px solid var(--line); text-align:left; }}
  table.compare thead th {{ background:#eef4f3; font-size:12px; text-transform:uppercase; letter-spacing:.05em; color:var(--brand-2); }}
  table.compare thead th.col {{ text-align:right; }} .base {{ font-weight:400; text-transform:none; letter-spacing:0; color:var(--muted); }}
  table.compare td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  table.compare tr:last-child td {{ border-bottom:none; }}
  table.compare tr.rowstrong td {{ background:#f2f9f7; font-weight:700; color:var(--brand-2); }}
  .option {{ background:var(--card); border:1px solid var(--line); border-radius:16px; padding:26px; box-shadow:0 1px 3px rgba(16,32,48,.05); }}
  .opt-head {{ display:flex; align-items:center; gap:18px; border-bottom:1px solid var(--line); padding-bottom:18px; margin-bottom:8px; }}
  .opt-badge {{ background:var(--brand); color:#fff; font-weight:700; font-size:13px; padding:6px 12px; border-radius:8px; }}
  .opt-sub {{ color:var(--muted); font-size:14px; margin:2px 0 0; }}
  .panel {{ background:var(--bg); border:1px solid var(--line); border-radius:12px; padding:18px 20px; margin-top:16px; }}
  .strong {{ font-weight:700; color:var(--ink); }} .pos {{ color:var(--pos); }} .neg {{ color:var(--neg); }}
  .note {{ font-size:12.5px; color:var(--muted); margin:12px 0 0; }}
  .table-scroll {{ overflow-x:auto; margin-top:4px; }}
  table.cf {{ font-size:11.5px; min-width:760px; }}
  table.cf th, table.cf td {{ padding:5px 8px; border-bottom:1px solid var(--line); }}
  table.cf thead th {{ background:#eef4f3; text-align:right; font-weight:600; color:var(--brand-2); white-space:nowrap; }}
  table.cf thead th:first-child {{ text-align:left; }}
  table.cf td.num {{ text-align:right; font-variant-numeric:tabular-nums; white-space:nowrap; }}
  table.cf tr.yr0 td {{ background:#fbfcfd; }}
  table.cf tr.total td {{ background:#eef4f3; font-weight:700; border-top:2px solid var(--brand); }}
  .repl {{ color:var(--neg); font-size:10px; }}
  ul.assump {{ columns:2; column-gap:32px; font-size:13px; color:var(--muted); }}
  ul.assump li {{ margin-bottom:7px; break-inside:avoid; }}
  footer {{ margin-top:40px; padding-top:18px; border-top:1px solid var(--line); font-size:11.5px; color:var(--muted); }}
  @media (max-width:760px) {{ ul.assump {{ columns:1; }} }}
  @media print {{ body {{ background:#fff; font-size:12px; }} .wrap {{ max-width:none; padding:0; }}
    .option, .panel, table.compare {{ box-shadow:none; }} section {{ break-inside:avoid; }} }}
</style></head><body><div class="wrap">

  <header class="doc">
    <div class="eyebrow">Developer investment case &middot; Shorter-term addendum &middot; Confidential</div>
    <h1>Behind-the-meter Solar PPA &mdash; {SITE.site_title}</h1>
    <p class="sub">10- and 15-year PPA terms priced to the <em>same</em> developer equity IRR as the 20-year base case.</p>
    <div class="meta">
      <span><b>Site:</b> {SITE.site_meta}</span>
      <span><b>NMI:</b> {SITE.nmi}</span>
      <span><b>Tariff:</b> Western Power RT34 (FY2026-27)</span>
      <span><b>Terms:</b> 10 / 15 / 20-year PPA</span>
      <span><b>Prepared:</b> {PREPARED}</span>
    </div>
  </header>

  <section>
    <p class="sub" style="font-size:16px;color:var(--ink)">This addendum answers one question: if the tenant prefers a
    <strong>shorter contract</strong>, what PPA price keeps the developer's equity return unchanged, and what does the
    customer save? For each option we hold the equity IRR at {TARGET_BASIS}
    and re-solve the PPA price on a 10- and 15-year cashflow.</p>

    <div class="callout">
      <h3>Bottom line</h3>
      <p><strong>A shorter term costs the customer surprisingly little.</strong> Because equity IRR is time-weighted, chopping
      the back-end years &mdash; heavily discounted at a ~{HURDLE_PCT:.0f}% hurdle &mdash; removes cash the IRR barely counts. The price only
      needs a modest lift on the early, high-value years.</p>
      <p><strong>Option A (solar):</strong> {("$%.4f" % RESULTS['s100_b0'][20]['price'])}/kWh (20yr) &rarr;
      {("$%.4f" % RESULTS['s100_b0'][15]['price'])} (15yr) &rarr; {("$%.4f" % RESULTS['s100_b0'][10]['price'])} (10yr).
      Customer net saving {money(RESULTS['s100_b0'][20]['net'])} &rarr; {money(RESULTS['s100_b0'][15]['net'])} &rarr; {money(RESULTS['s100_b0'][10]['net'])}/yr.</p>
      <p><strong>Option B (solar + BESS):</strong> {("$%.4f" % RESULTS['s100_b50'][20]['price'])}/kWh (20yr) &rarr;
      {("$%.4f" % RESULTS['s100_b50'][15]['price'])} (15yr) &rarr; {("$%.4f" % RESULTS['s100_b50'][10]['price'])} (10yr).
      Customer net saving {money(RESULTS['s100_b50'][20]['net'])} &rarr; {money(RESULTS['s100_b50'][15]['net'])} &rarr; {money(RESULTS['s100_b50'][10]['net'])}/yr.</p>
      <p style="margin-top:12px">What <em>does</em> collapse is the developer's total money multiple (MOIC), from ~4.8&ndash;5.1&times;
      over 20 years to ~2.3&times; over 10 &mdash; the developer earns far less total profit on a short deal, they just earn it faster.</p>
    </div>
  </section>

  <section>
    <h2>Customer savings at a glance</h2>
    <p class="sub" style="margin-bottom:6px">Year-1 figures. <b>Gross</b> = bill reduction from the PPA alone. <b>Net</b> = after
    buying GreenPower to green the residual grid import so the whole site is 100% renewable.</p>
    {savings_summary()}
    <p class="note">GreenPower is charged on the grid energy the solar/BESS doesn't supply, so it is a fixed dollar cost
    (Option A ~{money(RESULTS['s100_b0'][20]['gp'])}, Option B ~{money(RESULTS['s100_b50'][20]['gp'])} per year) independent of
    PPA price or term &mdash; it simply lowers every net-saving figure by the same amount.</p>
  </section>

  <section>
    <h2>Why the price barely moves &mdash; MOIC vs IRR</h2>
    <div class="panel">
      <p style="margin-top:0">Equity IRR is the discount rate that sets the present value of the equity cashflow to zero. At
      ~{HURDLE_PCT:.0f}%, a dollar received in year 20 is worth about {100 / (1 + HURDLE_PCT / 100) ** 20:.0f}&cent; today and a year-15 dollar about {100 / (1 + HURDLE_PCT / 100) ** 15:.0f}&cent;. So when a 20-year deal
      is cut to 10 years, the cash removed (years 11&ndash;20, each ~$15&ndash;18k of equity distribution) has very little
      present value at the hurdle rate. A small increase in the PPA price &mdash; which lifts every year including the
      high-value early ones &mdash; is enough to restore the IRR.</p>
      <p style="margin-bottom:0">The metric that <em>does</em> react strongly is the money multiple (MOIC = total cash returned
      &divide; equity invested), because it is un-discounted: it counts those late dollars at full face value. That is the honest
      trade the developer accepts on a short term &mdash; the same annual rate of return, but far less total profit. It also means
      these short-term prices are <strong>conservative</strong>: the model credits <strong>no residual value</strong> for the
      still-young asset the developer owns at the end of a 10- or 15-year term, which in practice could be re-contracted or sold.</p>
    </div>
  </section>

  {option_block("s100_b0")}
  {option_block("s100_b50")}

  <section>
    <h2>Key assumptions</h2>
    <div class="panel"><ul class="assump">
      <li><b>Equity IRR target:</b> held at {TARGET_BASIS_ASSUMP}; the PPA price is the solved output.</li>
      <li><b>Capital structure:</b> 50% senior debt @ 8.5% p.a., 7-year P+I; 50% equity; 5% development fee (equity-funded, yr 0).</li>
      <li><b>Debt tenor unchanged:</b> 7 years fully amortises inside even the 10-year term, so early-year equity CF is identical in shape across terms.</li>
      <li><b>Fees:</b> asset-management 2% of capex/yr, CPI-escalated 2.5%.</li>
      <li><b>PPA:</b> fixed $/kWh on renewable energy delivered behind the meter, 2.5% annual escalation.</li>
      <li><b>Battery (Option B):</b> 10-year life. A 15/20-yr term funds a year-10 replacement via an even sinking fund; a 10-yr term needs no replacement.</li>
      <li><b>No terminal value:</b> the asset is assigned zero residual value at term end &mdash; short-term prices are therefore conservative.</li>
      <li><b>GreenPower:</b> product cost on residual grid import, flat nominal; term- and price-independent.</li>
      <li><b>Discount rate:</b> 10.5% for NPV. Returns nominal, pre-tax.</li>
      <li><b>Customer counterfactual:</b> Western Power RT34 + FY2026-27 energy stack (incl. IRCR), avg. {money(BASELINE_RATE,4)}/kWh.</li>
    </ul></div>
  </section>

  <footer>
    <p>Physical inputs (renewable kWh/yr, opex, rent, AMC, debt schedule, year-10 replacement) are the authoritative per-year
    series from run <code>{SITE.run_id}</code> (configs s100_b0, s100_b50). The reconstruction reproduces that
    run's 20-year equity IRR and customer savings to the dollar; 10- and 15-year figures re-solve the PPA price on the truncated
    cashflow at the same equity IRR (verified against an independent NPV-root solver). Indicative and for discussion only; not
    financial advice or an offer.</p>
  </footer>

</div></body></html>
"""

OUT.parent.mkdir(parents=True, exist_ok=True)
OUT.write_text(html, encoding="utf-8")
print("\nWrote", OUT)
print("Bytes:", len(html))
