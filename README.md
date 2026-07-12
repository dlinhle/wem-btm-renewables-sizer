# wem-solar-bess-optimiser

Behind-the-meter solar + BESS sizing optimiser for the **Wholesale Electricity
Market (WEM / SWIS) in Western Australia**. Given a 30-minute load profile, the
tool builds a full grid-import cost stack — Western Power network charges,
wholesale energy, LGC/STC pass-throughs, AEMO IRCR (Reserve Capacity), ESS,
Market Fees, and an optional 100 %-renewable premium — and searches the
`(solar kW, BESS kWh)` design space for the configuration that maximises NPV
savings or renewable penetration subject to an IRR floor.

**Two analytical lenses on every positive-NPV config:**

1. **Stage 1 — Self-funded view.** Customer pays capex themselves and keeps
   every dollar of grid-cost savings. Produces NPV, **Self-funded Project
   IRR**, payback.
2. **Stage 2 — Developer view.** A third-party developer funds capex, charges
   a $/kWh PPA on renewable energy supplied to load, takes a development fee
   + annual asset-management fee, replaces the battery on a sinking-fund
   schedule, and raises non-recourse debt. Produces a PPA-price sensitivity
   table bracketing the customer-savings cap and the equity-IRR floor, with
   **Developer Project IRR** (post-fee, pre-debt) and **Equity IRR**
   (post-debt-service) at each price point. Configurable via the
   `developer:` block in the cost-stack YAML.

The full design lives in [`SPEC.md`](SPEC.md). This README is the human entry
point; AI agents should also read [`AGENTS.md`](AGENTS.md).

---

## Highlights

- **Three TUIs**:
  - `wem-optimiser` — multi-screen sizing workflow with a built-in **B**atch
    runner over `batch_inputs/`.
  - `wem-cost-stack` — focused per-load cost-stack calculator.
  - `wem-yaml-editor` — comment-preserving editor for the cost-stack YAML
    (Enter to edit a leaf, Ctrl-S to save, F5 to validate).
- **JSON CLI** (`wem-sizer`) for scripts and AI agents: `select-tariff`,
  `cost-stack`, `size`, `batch`, `anomaly-check`.
- **NEM12 input** (any of `.dat`, `.nem12`, or `.csv` extension — content is
  sniffed). E-channels sum into consumption; B-channels subtract; Q-channels
  surface as reactive import (kVArh); K-channels as reactive export (*not*
  controlled load); T-channels as apparent import (kVAh) — derived from
  `√(E² + Q²)` when no T-channel is present. Malformed `400` quality-event
  rows are auto-skipped (logged) so a single bad row doesn't reject the file.
  NMI provenance carried through into the report.
- **Auto-selects the cheapest non-residential Western Power tariff** the load
  is eligible for, from a curated pool of **RT2, RT5-RT8, RT14, RT34-RT37**.
  Eligibility envelope: RT2 / RT5 / RT14 max 1500 kVA; RT6 max 1500 kVA HV;
  RT7 / RT8 min 1000 kVA HV (opt-in only); RT34-RT37 unbounded LV (pricing
  tiered by kVA). Supports `--no-demand-tariffs` to exclude metered- and
  contract-demand tariffs. Default fallback tariff: **RT36**.
- **Per-cell tariff re-selection** (default ON; `--no-per-cell-tariff` to
  disable). Every sized (solar, BESS) cell re-runs the cheapest-tariff
  picker on its **post-dispatch residual** grid import and prices its
  with-system cost stack under that tariff. This captures the
  tariff-switch benefit that often shows up when a sized system flattens
  kVA enough to flip the customer off a demand tariff onto a flat
  tariff. The no-system baseline stays priced under the project-level
  tariff so the savings denominator stays apples-to-apples across cells.
- **20-year project life by default**, user-overridable.
- **Rule-based + perfect-foresight LP** dispatch, compared on the same data
  with degeneracy guards on the LP (per-interval upper bound on grid import +
  tie-breaker in the objective).
- **Auto-range** — the `size` CLI's `--auto-range` flag and the `batch` CLI's
  default per-project auto-suggestion infer the sweep grid from the load
  profile (solar max ≈ peak demand kW, BESS max ≈ peak × 2h, step 50). On a
  typical small commercial site this cuts ~121 cells to ~12, ~10× speed-up.
- **Rough → refine sweep** (`--coarse-refine`, opt-in) — evaluates every
  fine-grid cell with a year-1 + analytical NPV proxy, then re-runs only
  the top-`--refine-top-n` NPV winners with the full 20-year replay.
  Roughly 30-50× per-cell speedup on the rough pass; precise NPV/IRR
  retained for the winners. Each output row carries a `detail` tag
  (`refined` / `rough` / `baseline`) so reviewers can see which numbers
  are precise vs estimated.
- **Optional Numba acceleration** (`pip install -e .[accel]`) — JIT-
  compiles the per-interval BESS dispatch kernel. Drops a typical sweep
  cell from ~270 ms → ~100 ms after warmup. Pure-Python fallback when
  Numba isn't installed; results are numerically identical.
- **Outputs every run produces**:
  - Annual summary CSV (one row per sweep config) with `grid_import_mwh`,
    `renewable_supplied_mwh`, `solar_absorbed_mwh`, `solar_absorption_pct`,
    `ircr_capacity_mw`, NPV, **Self-funded IRR**, payback, plus stage-2
    columns `dev_ppa_min_per_kwh` / `dev_ppa_max_per_kwh` / `dev_feasible`.
  - Styled HTML report — **sortable table** (default Self-funded IRR
    descending), pinned no-renewables baseline row (the (0 kW, 0 kWh) cell —
    short-circuits to honest zeros for savings / NPV / IRR / payback rather
    than the phantom-system artefact from clamping zero capacity), **three
    click-to-open modals per config**:
    - **View** — year-by-year cashflow table, average-day profile,
      load-duration curve, stacked 30-min interval chart per month with hover
      tooltip, plus a **30-min BESS dispatch chart** (charge / discharge bars
      and SoC line for the same month). From inside this modal, **View PPA
      pricing sensitivity (developer overlay)** opens stage 2.
    - **Cost** — year-1 cost-stack breakdown by component ($ and $/kWh) for
      scenario vs no-renewables baseline, plus an alternative-tariffs table
      flagging eligible/ineligible WP tariffs.
    - **Developer overlay** (stage 2) — 12-column PPA-price sensitivity
      table; click any row for a per-price-point cashflow detail modal with
      bar charts + tables for annual PPA payments, Developer Project CF,
      debt service, and equity CF, plus management-fee KPIs at the top.
  - PDF report (A4, left-aligned).
  - Per-config XLSX cashflow model — best-practice financial layout (years
    flow left to right). Stage-1 sheets always present (Summary · Cashflow
    model · Capex breakdown · Cost breakdown · Tariff alternatives); when
    stage-2 is feasible, four more sheets are appended: PPA_Sensitivity ·
    Developer_CF_by_PPA · Debt_Schedule · Equity_CF_by_PPA.
  - `assumptions.json` + `assumptions.md` — every input that drove the run.
- **Batch mode**: drop one project subfolder per load into `batch_inputs/`,
  hit `B` in the optimiser TUI (or `wem-sizer batch`), and every project
  runs end-to-end with a cross-project top-3 summary HTML + PDF at the root.
  The summary's per-project card shows a **baseline row + top-3 by NPV**
  with a compact "Grid import yr-1" cell (baseline cost on the baseline
  row, with-system residual on the top-3 rows), and a separate
  **developer-overlay viability** table sorted by year-1 renewable share
  with PPA / equity-IRR / customer-savings ranges packed into compound
  columns so everything fits without horizontal scrolling. A collapsible
  **Common energy & capex assumptions** block surfaces any
  `assumptions.json` field that is identical across every successful
  project in the batch.
- **`scripts/compare_batches.py`** — diff two `batch_outputs/<batch>/`
  runs cell-by-cell: flags configs present in one batch only, NPV/IRR
  sign flips, relative deltas above a threshold, and per-cell sanity
  violations in the new run (IRCR-with-BESS > baseline IRCR, renewable
  % out of [0, 100], savings > baseline cost, payback < 0, etc.).
- **90+ unit tests + integration test** against a synthetic 500 MWh factory
  load.

---

## Install (editable)

Python ≥ 3.11. From a fresh venv:

```bash
pip install -e .[test]            # run tests
pip install -e .[test,accel]      # + optional Numba JIT for the BESS dispatch loop
```

The `accel` extra installs Numba. The dispatch kernel auto-falls-back to pure
Python when Numba isn't present — install only when sweep wall-time matters.

The active Western Power price list is **2026-27**, vendored under
`src/wem_solar_bess_optimiser/data/price_lists/2026-27/`. The prior **2025-26**
list stays vendored alongside it for multi-year (20-year replay) runs, which
reach it via the per-FY context manager. Future-year refreshes (the `--fy`
selects the vendored directory; register the source URL in `XLSX_URL_BY_FY`):

```bash
python -m wem_solar_bess_optimiser.data.price_refresh --fy 2026-27
```

After vendoring a new FY, bump `ACTIVE_FY_PRICE_LIST` in
`src/wem_solar_bess_optimiser/__init__.py` to make it the default.

---

## Folder conventions (all gitignored)

```
inputs/                  single-project load files (.csv or .dat/.nem12 — content-sniffed)
inputs/solar_profiles/   user-supplied Helioscope CSVs (specific PV profiles)
outputs/                 one timestamped subfolder per run (random adjective-animal name,
                         or explicit via scripts/new_run_dir.py <name>)
batch_inputs/            one subfolder per project for batch mode
batch_outputs/           one timestamped batch folder; per-project subfolders inside
solar_base_data/         vendored Helioscope CSVs by azimuth — 36 subfolders named
                         0, 10, 20, …, 350 (degrees, 0 = North). 100 kWp DC base.
```

---

## Quick start

### 1. Cost stack for an existing load profile (TUI)

```bash
wem-cost-stack inputs/my_load.csv
# or with options:
wem-cost-stack my_load.csv --tariff auto --voltage LV --pf 0.9 --no-demand-tariffs
```

Leave `--tariff` as `auto` (the default) to auto-select the cheapest eligible
non-residential WP network tariff. The screen shows each component in annual $
and average $/kWh, the IRCR cap-year capacity allocation, and the full tariff
comparison.

### 2. Sizing sweep (TUI)

```bash
wem-optimiser
```

Navigates Load → Site → Solar → Cost stack → BESS → Optimiser → Results. Press
**B** on the home screen to run the batch mode against `batch_inputs/`.

### 3. Edit the cost stack (TUI)

```bash
wem-yaml-editor src/wem_solar_bess_optimiser/data/cost_stack_template.yaml
```

- Arrow keys navigate the tree.
- **Enter** on a scalar leaf opens an inline editor.
- **Ctrl+S** saves in place; **F2** saves as a new path.
- **F5** validates against the loader.
- Comments and blank lines are preserved (`ruamel.yaml` round-trip).

The cost-stack YAML carries the standard `system_assumptions` block too —
solar degradation, BESS SoC bounds (10–90 %, 80 % usable), RTE (92 % round-trip).
Edit those values once, all sizing runs pick them up.

### 4. Sizing from the shell or scripts (JSON CLI)

```bash
wem-sizer select-tariff --load inputs/load.csv
wem-sizer cost-stack    --load inputs/load.csv --no-demand-tariffs
wem-sizer size          --load inputs/load.csv \
                        --auto-range \
                        --project-life-years 20 \
                        --output-dir outputs/my-run
# Rough → refine sweep (faster on large grids):
wem-sizer size          --load inputs/load.csv \
                        --auto-range --coarse-refine \
                        --refine-top-n 10 \
                        --output-dir outputs/my-run
# Explicit sweep grid:
wem-sizer size          --load inputs/load.csv \
                        --solar-kw-range 0 500 50 \
                        --bess-kwh-range 0 500 50 \
                        --workers 3
# Use a specific Helioscope CSV instead of the azimuth default:
wem-sizer size          --load inputs/load.csv \
                        --solar-profile inputs/solar_profiles/my-array.csv
wem-sizer anomaly-check --load inputs/load.csv
# Batch over batch_inputs/ — auto-range is ON by default per project;
# `--no-auto-range` reverts to the explicit --solar/--bess ranges.
wem-sizer batch         --name spring-portfolio --workers 3
```

### Solar generation profile sources (in priority order)

1. **`--solar-profile <PATH>`** — specific Helioscope CSV (typically dropped
   into `inputs/solar_profiles/`). Override the assumed DC kWp base with
   `--solar-profile-base-kwp` if your CSV isn't a 100 kWp simulation.
2. **`--azimuth <DEG>`** (default 0) — picks the nearest folder under
   `solar_base_data/` whose azimuth matches (0 = North, 90 = East, etc.).
   Folders are at 10° increments.
3. **Synthetic half-sine** fallback if neither `solar_base_data/` nor an
   explicit profile is available.

All sources are normalised to **kWh per kW DC** and scaled linearly by the
candidate solar kW (so a 500 kW system = 5× a 100 kWp profile).

### Coupling topology

Solar + BESS default to **AC-coupled**. Override with `--coupling DC` on the
CLI when the user has a DC-coupled inverter / battery pair (charge from solar
bypasses one inverter conversion, but charge + discharge share the inverter
rating). The choice flows through to every config the sweep evaluates.

All sub-commands emit JSON on stdout. Errors → stderr with a JSON envelope.

### 5. Python API

```python
from wem_solar_bess_optimiser.api import (
    load_profile, select_tariff, compute_cost_stack, run_sizing_sweep,
)

load = load_profile("inputs/my_load.csv")    # CSV or NEM12 — auto-detects
sel  = select_tariff(load, voltage="LV")
cs   = compute_cost_stack(load)              # auto-selects cheapest tariff
sw   = run_sizing_sweep(
    load,
    solar_kw_range=(0, 500, 50),
    bess_kwh_range=(0, 500, 50),
    project_life_years=20,
    output_dir="outputs/my-run",
)
print(sw.best.npv_aud, sw.best.tariff, sw.best.ircr_capacity_mw)
```

---

## Outputs

Per the project convention, runs land under `outputs/<YYYYMMDD-HHMMSS>_<name>/`
(gitignored). Use `python scripts/new_run_dir.py [name]` to create a fresh
timestamped directory (random `adjective-animal` if omitted).

Each bundle contains:

| File                        | Contents                                                                            |
| --------------------------- | ----------------------------------------------------------------------------------- |
| `annual_summary.csv`        | One row per sweep config (capex, NPV, IRR, payback, MWh flows, absorption %)        |
| `report.html`               | Styled, left-aligned HTML report with KPI cards + sortable table + drill-in modals |
| `report.pdf`                | A4 PDF summary                                                                      |
| `assumptions.json/.md`      | Everything that fed the run (load metadata, tariff, finance, solar/BESS standard assumptions) |
| `cashflows/<config>.xlsx`   | Per-config financial model (Summary · Cashflow · Capex · Cost breakdown · Tariff alternatives) |
| `tariff_selection.json`     | Detail behind the auto-selected tariff: every candidate with eligibility reason and priced annual cost |
| `cost_stack.json`           | Baseline grid-import cost stack for the load                                       |
| `sizing_sweep.json`         | Machine-readable sweep result                                                       |
| `calendar_map.csv`          | Year-1 → year-N timestamp map used by the replay                                    |

Batch mode produces `batch_outputs/<YYYYMMDD-HHMMSS>_<batch>/` with the same
bundle per project plus `batch_summary.html`, `batch_summary.pdf`, and
`batch_index.json` at the root showing the top 3 configs per project.

---

## Project layout

```
src/wem_solar_bess_optimiser/
  api.py                       # public Python API (used by CLI + agents)
  cli.py                       # JSON CLI: `wem-sizer`
  batch.py                     # batch-mode driver
  domain/types.py              # pydantic v2 models
  io/                          # CSV, NEM12 (via nemreader), XLSX/HTML/PDF exporter
  cost_stack/                  # YAML loader, stack orchestrator, network charges,
                               # tariff_selection.py (cheapest non-res picker)
  solar/                       # profile sources (synthetic, PVGIS, user CSV), AC model
  bess/                        # rule + LP dispatchers, AC/DC coupling
  optimiser/                   # year-1 eval, sweep, replay, finance
  tui/                         # main optimiser TUI (batch prompt on home screen)
  tui_cost_stack/              # standalone cost-stack TUI
  tui_yaml/                    # YAML editor TUI (Enter to edit, Ctrl-S save, F5 validate)
  utils/                       # interval/FY/cap-year helpers, calendar map
  data/                        # vendored Western Power price list + cost-stack template
scripts/
  anomaly_check.py             # full-pipeline plausibility checks (gates CI)
  new_run_dir.py               # create timestamped outputs/ folder
tests/
  unit/                        # pytest unit tests (90+)
  integration/                 # end-to-end test against the 500 MWh factory fixture
  fixtures/                    # synthetic factory load CSV + sample NEM12 + makers
```

---

## Testing

```bash
pytest                                     # full suite
pytest tests/integration -x                # just the end-to-end test
WEM_PROJECT_LIFE_YEARS=10 pytest tests/integration   # override horizon
WEM_TARIFF=RT19 pytest tests/integration   # force a specific tariff
```

`scripts/anomaly_check.py` runs end-to-end on any load file (defaults to the
factory fixture) and prints PASS / WARN / FAIL for ~25 plausibility checks.
CI can gate on its exit code (= number of FAILs).

---

## Known limitations / non-defaults

- **IRCR window-proxy** is the default (no AEMO CSV fetch). Switch to
  `actual_12_peak` in the cost-stack YAML when you have the data.
- **IRCR shave caps at ~77 % of `BESS_kW × ratios`** at default 2-hour
  BESS duration (`bess_c_rate = 0.5`). The fair-share dispatch splits
  usable energy evenly across the four in-window 30-min slots; energy
  budget = `0.8 × η × E_kWh` ≈ `0.77 × P_kW` per slot. For closer to
  full `P_kW × ratios` shave, lengthen duration via
  `OptimiserConfig.bess_c_rate` (`0.25` → 4h). Currently API/YAML only —
  not exposed on the CLI yet.
- **`fy_end` for tariff selection**: the latest interval's FY is used, then the
  selector falls back to the latest vendored FY if that doesn't have a price
  list — so cost calc doesn't silently collapse to the fallback tariff.
- **Default capex** ($1600/kW solar, $500/kWh BESS, $20k fixed BoS) is
  conservative. Edit in the YAML or override via `FinanceConfig`. The fixed
  BoS is **excluded** from the no-renewables baseline so the baseline NPV is
  a true zero-cost reference.
- The factory fixture's 64 kVA peak is below the 120 kVA threshold of every
  energy-only LV non-residential tariff, so `--no-demand-tariffs` may return
  no eligible tariff for medium-sized C&I customers. The selector reports the
  per-tariff disqualifying reason rather than silently falling back.

---

## License

See `LICENSE` (or repo metadata) — internal project, distributed alongside
[`wp_tariff_calculator`](https://github.com/dlinhle/wem-electricity-price-calculator).

---

## Self-hosted web app (`wem-web`)

A FastAPI + HTMX web front end over the same engine, built around a
**site-first workflow**:

1. **Sites** — import a load profile once (CSV or NEM12; multi-NMI files
   prompt for the meter) as a **named Site** that also stores the site's
   standing data: voltage, power factor, TNI, distance to substation,
   contract max demand. Import one at a time, or bulk via **Import
   multiple** (loose files or a ZIP with one folder per site — one Site
   per file, names editable before import, optionally grouped straight
   into a new Batch).
2. **Batches** — named groups of Sites with editable membership.
3. **Runs** — launch **sizing** or **WP tariff optimisation** from any
   Site or any Batch. Standing data prefills from the Site (overridable
   per run). Batch runs price **each site under its own standing data**,
   snapshotted into a run manifest at queue time — load files are
   referenced from the durable site store (never re-uploaded), and
   *Re-run* replays the same manifest.

Execution is parallel and bounded: `MAX_CONCURRENT_JOBS` worker threads run
several jobs at once, a batch fans its sites across `BATCH_SITE_WORKERS`
threads, and one global `WORKER_BUDGET` caps the total live sweep worker
processes so the box is never oversubscribed. Running batch jobs show a live
per-site checklist plus a completed-sites progress bar.

Also: admin-managed user accounts (session-cookie login, argon2 passwords),
SQLite-backed cancellable job queue with progress polling, versioned global
cost-stack assumptions with an in-browser YAML editor + validation + diff,
per-run assumption overrides, realized-assumptions viewer per run, ZIP export
(HTML + PDF + CSV/XLSX) for every run, batch, and batch site, and **light +
dark themes** — the palette has a single source of truth
(`src/wem_solar_bess_optimiser/branding.py`) shared by the app's design
tokens (`/static/tokens.css`) and the HTML/PDF/XLSX report exporters.

### Run locally

```bash
pip install -e ".[web]"
wem-web-admin create-admin --username admin   # prompts for password
wem-web                                        # http://127.0.0.1:8000
```

State lives under `DATA_DIR` (default `./web_data`): SQLite DB, the durable
per-site load store (`sites/`), batch-run manifests (`batch_inputs/`), and
output bundles. Orphaned manifests and stale upload staging are pruned at
startup.

Environment variables:

| Variable              | Default        | Meaning                                                  |
| --------------------- | -------------- | -------------------------------------------------------- |
| `DATA_DIR`            | `./web_data`   | Single writable root for all state                       |
| `SECRET_KEY`          | `dev-insecure` | Session-cookie signing key — set in production           |
| `COOKIE_SECURE`       | `0`            | Set `1` behind HTTPS                                     |
| `SWEEP_WORKERS`       | `1`            | Worker processes per sizing sweep                        |
| `MAX_CONCURRENT_JOBS` | `2`            | Jobs executing at once                                   |
| `BATCH_SITE_WORKERS`  | budget ÷ sweep | Sites running in parallel inside one batch job           |
| `WORKER_BUDGET`       | CPU count      | Hard global cap on live sweep processes across all jobs  |

### Run with Docker

```bash
docker compose up -d --build
docker compose run --rm web wem-web-admin create-admin --username admin
# open http://localhost:8000
```

The compose file mounts a `wem_data` volume at `/data` for all state.

Notes:
- **Keep uvicorn at `--workers 1`** - the job workers run in-process and
  SQLite has a single writer. Scale throughput with the parallelism
  variables above (`MAX_CONCURRENT_JOBS` × `BATCH_SITE_WORKERS` ×
  `SWEEP_WORKERS`, all governed by `WORKER_BUDGET`), not uvicorn workers.
- The Docker image installs the package **editable** so
  `solar_base_data/` (copied into the image) resolves; a plain install would
  silently fall back to synthetic solar profiles.
- CSRF posture: all mutations are POST with a `SameSite=Lax` session cookie -
  adequate for an internal tool; put a TLS proxy in front and set
  `COOKIE_SECURE=1` for anything reachable beyond your LAN.
