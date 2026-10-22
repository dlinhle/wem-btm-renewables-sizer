# AGENTS.md

This file tells an AI agent how to use `wem-solar-bess-optimiser` as a tool.
It assumes the agent is reading code at this checkout, not querying a remote
service.

## What this tool does

- Calculates the full **WEM (Western Australia SWIS) grid-import cost stack**
  for a 30-minute load profile: Western Power network charges, wholesale or
  retail energy, LGC, STC, AEMO IRCR, ESS, market fees, optional renewable
  premium, DLF×TLF losses uplift.
- **Auto-selects the cheapest eligible non-residential Western Power network
  tariff** for a load. Filters available: voltage, peak kVA band, annual MWh,
  exclude metered/contract-demand tariffs.
- **Per-cell tariff re-selection** during a sweep (default ON; pass
  `--no-per-cell-tariff` or `per_cell_tariff=False` to disable). Each
  sized cell re-runs the cheapest-tariff picker on its **post-dispatch
  residual** grid import and prices its with-system cost stack under
  that tariff — captures the tariff-switch benefit when a sized system
  flattens kVA enough to flip the customer off a demand tariff onto a
  flat one. The no-system baseline is always costed under the
  project-level tariff so the savings denominator stays apples-to-apples
  across cells. With the LP's network signal on (the default), a cell
  whose residual switches tariff is dispatched again under the new
  tariff and the cheaper of the two results is kept; the rule dispatch
  is not re-run (only its post-dispatch cost stack changes).
- Runs a **(solar kW × BESS kWh) sweep** with rule-based or LP dispatch and a
  configurable-horizon (default 20 yr) project-life NPV/IRR/payback. The
  perfect-foresight **LP charges the battery from the grid whenever that
  lowers the year's cost** (not only from solar surplus) and sees the
  network tariff — its time-of-use energy rate and demand charge — on top
  of the volumetric stack and the IRCR peak term (`--no-grid-charge` /
  `--no-network-signal` to opt out; the rule dispatch uses neither). Supports
  per-load **auto-range** (`--auto-range`) so the sweep grid scales to peak
  demand rather than the default 0-500 kW × 0-500 kWh.
- **Stage 2 — developer overlay.** For every positive-NPV config, computes a
  PPA-price sensitivity assuming a third-party developer funds capex, charges
  $/kWh × renewable-supplied-to-load, takes a development fee + annual asset-
  management fee, replaces the battery from a sinking fund (contributions
  spread **evenly across the years preceding each replacement** — nominal
  AUD, no escalation), and raises debt. Bracket: min PPA = lowest price
  achieving the equity-IRR floor (default 11%); max PPA = highest price where
  year-1 customer net savings ≥ 0. Exposes **Developer Project IRR**
  (post-fee, pre-debt) and **Equity IRR** (post-debt-service) for each price
  point. Configurable via the `developer:` block in the cost-stack YAML.
- Produces a bundle that includes:
  - `report.html` — interactive sortable table; **three** click-to-open modals
    per config (cashflow drill-down + cost breakdown vs baseline + developer
    PPA-pricing sensitivity with a second-level per-price-point cashflow
    detail).
  - `report.pdf` — print-ready summary.
  - `cashflows/<config>.xlsx` — full per-config financial model. Stage-1
    sheets: Summary · Cashflow model · Capex breakdown · Cost breakdown ·
    Tariff alternatives. When stage-2 is feasible, four more sheets are
    appended: PPA_Sensitivity · Developer_CF_by_PPA · Debt_Schedule ·
    Equity_CF_by_PPA.
  - `assumptions.json/.md` — every input that drove the run.
  - `annual_summary.csv` includes stage-2 columns: `dev_ppa_min_per_kwh`,
    `dev_ppa_max_per_kwh`, `dev_feasible`, `dev_equity_irr_at_ppa_min_pct`
    (the equity IRR achieved at the min-PPA price point). `None`/empty when
    stage-1 NPV ≤ 0 or the developer block is disabled.
  - `annual_summary.csv` also carries a `detail` column tagging each row's
    evaluation depth: `"refined"` (full 20-year replay), `"rough"` (year-1
    + analytical NPV proxy — when `--coarse-refine` is set, all but the
    top-N NPV winners), or `"baseline"` (the no-system `s0_b0` reference).

## Preferred surface: `wem-sizer` (JSON CLI)

Every sub-command emits JSON on stdout. Errors → stderr with shape
`{"error": "...", "kind": "ExceptionClassName"}` and a non-zero exit code.

### `wem-sizer select-tariff`

Pick the cheapest eligible non-residential tariff for a load.

```bash
wem-sizer select-tariff --load <PATH> \
                        [--nmi <NMI>] \
                        [--voltage LV|HV] \
                        [--power-factor 0.9] \
                        [--no-demand-tariffs]
```

Response shape (`TariffSelectionResult`):

```json
{
  "chosen": "RT15",
  "candidates": [
    {"code": "RT15", "eligible": true, "reason": "ok", "annual_aud": 14070.0},
    {"code": "RT5",  "eligible": false, "reason": "peak 64 kVA below min 120.0", "annual_aud": null},
    {"code": "RT1",  "eligible": false, "reason": "residential", "annual_aud": null}
  ],
  "load_summary": {"annual_mwh": 153.1, "peak_kva": 64.4, "peak_kw": 61.2},
  "fy_end": 2026
}
```

`chosen` is `""` when no tariff fits the constraints (e.g.
`--no-demand-tariffs` and the load peaks above the 120 kVA cap for every
energy-only non-res tariff).

### `wem-sizer cost-stack`

Compute per-component cost for the load.

```bash
wem-sizer cost-stack --load <PATH> [--tariff <CODE>] [--yaml <PATH>] \
                     [--voltage LV|HV] [--no-demand-tariffs]
```

Response shape (`CostStackSummary`):

```json
{
  "tariff": "RT15",
  "total_aud": 40829.0,
  "avg_aud_per_kwh": 0.2667,
  "components": {
    "energy": 15397.0, "network": 14070.0, "ircr": 8423.0,
    "ess": 240.0, "market_fees": 80.0,
    "lgc": 54.0, "stc": 750.0, "renewable_product": 0.0,
    "export_revenue": 0.0
  },
  "avg_components_aud_per_kwh": { … },
  "total_load_kwh": 153100.0,
  "days": 365
}
```

### `wem-sizer size`

Run a sizing sweep and project-life replay.

```bash
wem-sizer size --load <PATH> \
               --solar-kw-range 0 500 50 \
               --bess-kwh-range 0 500 50 \
               --project-life-years 20 \
               [--auto-range] \
               [--dispatch rule|lp] \
               [--tariff <CODE>] \
               [--no-per-cell-tariff] \
               [--no-grid-charge] [--no-network-signal] \
               [--workers N] \
               [--output-dir outputs/<NAME>]
```

`--no-grid-charge` restricts LP battery charging to solar surplus;
`--no-network-signal` dispatches the LP on the volumetric price and IRCR
term alone. By default the LP may charge from the grid and prices the
baseline tariff's network charges in its objective (each interval's own
FY list). Both flags are LP-only and recorded in `assumptions.json`
under `optimiser.lp_grid_charge` / `optimiser.lp_network_signal`. API:
`run_sizing_sweep(..., lp_grid_charge=True, lp_network_signal=True)`.

`--no-per-cell-tariff` turns off the per-cell tariff re-selection that
runs by default. With per-cell tariff on, each sized cell re-picks the
cheapest eligible tariff on its post-dispatch residual `grid_import`
and prices its with-system cost stack under that tariff (captures the
tariff-switch benefit when a system flattens kVA off a demand tariff).
The no-system baseline is always costed under the project-level
tariff. Use `--no-per-cell-tariff` to lock every cell to one tariff
(e.g. when comparing against an existing model that doesn't allow
tariff switching).

`--auto-range` derives the sweep grid from the load's peak demand
(solar max ≈ peak, BESS max ≈ peak × 2h, step 50). It overrides the
explicit `--solar-kw-range`/`--bess-kwh-range` arguments. Useful when
running many sites of different scales — cuts the typical 121-cell grid
to ~12 cells for small commercial loads.

**Two-stage rough → refine sweep (opt-in)** — `--coarse-refine`
evaluates every fine-grid cell with a year-1 dispatch + analytical NPV
proxy (cheap), then re-runs the top-N NPV winners with the full
20-year replay. Knobs:

- `--coarse-step-multiplier N` (default 4) — coarse step size relative
  to fine step. Currently informational; the rough pass walks the full
  fine grid.
- `--refine-top-n N` (default 10) — how many NPV winners get the
  precise replay.
- `--refine-window-steps N` (default 1) — refine window radius around
  each winner in coarse-step units.

Each `SweepSummary.configs` row carries a `detail` tag (`"refined"` /
`"rough"` / `"baseline"`) so agents can distinguish precise vs
estimated NPV/IRR.

Response shape (`SweepSummary`):

```json
{
  "n_configs": 25,
  "project_life_years": 20,
  "best": {
    "solar_dc_kw": 50, "bess_kwh": 50, "bess_kw": 25,
    "tariff": "RT15", "ircr_capacity_mw": 0.047,
    "savings_year1_aud": 15515, "renewable_pct_year1": 43.3,
    "capex_aud": 103750, "npv_aud": 28161, "irr_pct": 14.2, "payback_years": 6.87
  },
  "configs": [ { … } ],
  "export_paths": {"csv": "...", "html": "...", "pdf": "...", "calendar_map": "..."}
}
```

When `--output-dir` is provided, the bundle (CSV + HTML + PDF + per-config
XLSX + calendar map + assumptions) is also written to disk.

### `wem-sizer batch`

Iterate over every project subfolder in `batch_inputs/` and run the full
sizing pipeline. Outputs `batch_outputs/<YYYYMMDD-HHMMSS>_<batch_name>/` with
per-project bundles and a cross-project HTML + PDF top-3 summary at the root.

```bash
wem-sizer batch [--name <BATCH>] \
                [--solar-kw-range 0 500 50] \
                [--bess-kwh-range 0 500 50] \
                [--project-life-years 20] \
                [--workers N] \
                [--no-auto-range]
```

Per-project **auto-range is ON by default** in batch mode (each project's
sweep grid is sized to its load's peak). Pass `--no-auto-range` to revert
to the explicit `--solar-kw-range` / `--bess-kwh-range` values.

`batch` also accepts `--coarse-refine` + the same refine-tuning flags as
`size` — applied per-project independently — and `--no-grid-charge` /
`--no-network-signal` (`run_batch(..., lp_grid_charge=, lp_network_signal=)`).

The cross-project `batch_summary.html` includes:

- One card per project with a **baseline (s0_b0) row** and the top-3 by
  NPV. Each row carries a compact "Grid import yr-1" cell — *baseline*
  cost on the baseline row, *with-system residual* cost on top-3 rows
  (the $ and $/kWh the customer would actually pay after the system is
  installed).
- A **developer-overlay viability** table sorted by year-1 renewable
  share, with PPA range / equity-IRR range / customer-savings range /
  fees compressed into compound columns so the table fits the page.
- A collapsible **Common energy & capex assumptions** block listing
  any `assumptions.json` fields that are identical across every
  successful project — sources of project-specific vs batch-constant
  variability at a glance.

### `wem-sizer anomaly-check`

Run ~25 plausibility checks against the full pipeline (PASS/WARN/FAIL counts).

```bash
wem-sizer anomaly-check --load <PATH> --project-life-years 20
```

Response: `{"pass": N, "warn": N, "fail": N}`. Exit code = number of FAILs.

## Library surface: `wem_solar_bess_optimiser.api`

Every CLI sub-command maps 1:1 to a Python function. Use this when the agent
is embedded in a Python runtime (faster — no subprocess, no JSON re-encode).

```python
from wem_solar_bess_optimiser.api import (
    load_profile, select_tariff, compute_cost_stack, run_sizing_sweep,
    Year1Summary, CostStackSummary, SweepSummary,
)

load = load_profile("path/to/load.csv")      # also accepts NEM12 .dat / .csv (content-sniffed)
result = select_tariff(load, voltage="LV", exclude_demand_tariffs=False)
stack  = compute_cost_stack(load)
sweep  = run_sizing_sweep(
    load,
    solar_kw_range=(0, 500, 50),
    bess_kwh_range=(0, 500, 50),
    project_life_years=20,
    output_dir="outputs/my-run",
)
```

Return values are dataclasses — convert to dict with `dataclasses.asdict`
if you need a JSON-shaped payload.

`run_sizing_sweep` accepts `site_standing=SiteStandingData(...)` to price
under a full standing-data record (TNI, distance to substation, contract
max demand, voltage, power factor). When given, it wins over the
`voltage=` / `power_factor=` scalars; when omitted, the scalars build a
default record (TNI `WMUR`) — the pre-existing behaviour.

### Batch library surface: `wem_solar_bess_optimiser.batch.run_batch`

Two ways to define the project set:

1. **Directory scan** (`batch_inputs=Path(...)`) — one subfolder per
   project, first NEM12/CSV in each is the load. This is what
   `wem-sizer batch` uses. Projects get `nmi=None` (multi-NMI NEM12
   files fail here) and the batch-wide `voltage`/`power_factor`.
2. **Explicit specs** (`projects=[BatchProject(name, load_path, nmi,
   standing), ...]`) — each project carries its own NMI and
   `SiteStandingData`, so per-site standing data and multi-NMI files
   work. This is what the web app uses (built from its run manifest).

Parallelism: `site_workers=N` fans projects across a thread pool
(threads orchestrate; each project's sweep does CPU work in its own
`workers=` processes). Pass a shared
`utils.concurrency.WorkerBudget(total)` as `worker_budget=` to cap the
total live sweep processes across everything running in the process —
its `reserve(n)` is an atomic all-or-nothing multi-permit acquisition
(taking permits one at a time deadlocks). Defaults (`site_workers=1`,
`worker_budget=None`) are serial, matching the CLI.

Cancellation: a `utils.concurrency.RunCancelled` raised from the
`progress` callback aborts the whole batch (queued projects cancelled);
any other exception is isolated to its project (`ProjectResult.error`).
`on_project_done=` fires per finished project — use it to stream
partial results.

## Input file conventions

### Load profile CSV

- Required columns: `Interval_Start`, `kWh`.
- Optional: `kVArh` (reactive — surfaced to BESS dispatcher).
- 30-min cadence, monotonically increasing, no duplicates.
- ≥12 contiguous months. The most recent 12 months are auto-selected.

### NEM12 v2 file

- File extensions `.dat`, `.nem12`, or `.csv` — content is sniffed for the
  AEMO `100,NEM12,...` header, so a `.csv`-named NEM12 routes correctly.
- **E-channels (E1, E2, …) are kWh consumption.** Multiple E suffixes are summed.
- B-channels are export and subtracted to give net consumption.
- Q-channels are reactive import (kVArh) — surfaced as `kVArh_import`.
- K-channels are reactive export (kVArh) — surfaced as `kVArh_export`. *Not* controlled load.
- T-channels are apparent import (kVAh) — surfaced as `kVAh_import` directly when present; otherwise derived from `sqrt(E² + Q²)` per interval.
- Any other suffix carrying > 0.5 MWh triggers a warning — review whether it represents site consumption.
- Multi-NMI files require `--nmi <NMI>` (CLI) or `nmi=<NMI>` (API).
- Malformed `400` (quality-event) rows where the end interval is earlier
  than the start interval — `nemreader` rejects these and aborts the whole
  file — are silently dropped before parsing. The line number of each
  dropped row is logged at WARNING level. The 300-row interval data itself
  is unaffected.
- The NMI used + channels considered are surfaced in the report's Load
  assumptions card.

### Optional acceleration: `pip install -e .[accel]`

Installs **numba** as an optional dependency. The rule-based dispatch
loop in `bess/dispatch_rule.py` is structured so its inner kernel is
JIT-compiled when Numba is importable, otherwise the same arithmetic
runs as pure Python. Typical per-sweep-cell wall time drops from
~270 ms → ~100 ms after warmup. No code path changes; results are
numerically identical (tested by `tests/unit/test_bess_rule_numba.py`).

### Cost-stack YAML

- Default: `src/wem_solar_bess_optimiser/data/cost_stack_template.yaml`.
- Schema described in `SPEC.md §5`.
- Edit interactively with `wem-yaml-editor` (Enter on a leaf to edit;
  Ctrl-S saves; F5 validates) or pass `--yaml <PATH>` to the CLI.
- Carries a `system_assumptions` block with the physical-model defaults
  (solar degradation 0.5 %/yr, BESS SoC 10–90 %, RTE 92 % round-trip,
  BESS degradation 2 %/yr). Edit those values once, every sizing run
  picks them up.

## Web app architecture (for agents editing `web/`)

The self-hosted web app (`wem-web`, FastAPI + HTMX + SQLite) is a thin layer
over the same engine, built around a **site-first** model:

- **Sites** (`web/sites.py`) — a Site = one load file stored durably under
  `DATA_DIR/sites/<id>/` (**exactly one file per dir** — the job executor
  picks `files[0]`) + standing data columns on the `sites` table. Importing
  always creates a Site; runs launch from Sites, never from raw uploads.
- **Batches** (`web/batches.py`) — named groups of Sites (`batches` +
  `batch_sites` tables). A batch *run* writes a queue-time snapshot to
  `DATA_DIR/batch_inputs/<uuid>/manifest.json` (membership, per-site NMI +
  standing, load paths referencing the site dirs) and points the job's
  `input_dir` at it. Re-run replays the manifest; a since-deleted site fails
  as one isolated project. Orphaned manifests + stale upload staging are
  pruned at startup (`jobs.prune_batch_inputs`).
- **Jobs** (`web/jobs.py`) — a pool of `MAX_CONCURRENT_JOBS` worker threads
  claims queued jobs (atomic `UPDATE … WHERE status='queued'`); one shared
  `WorkerBudget(WORKER_BUDGET)` caps live sweep processes across all jobs;
  batch jobs pass `site_workers=BATCH_SITE_WORKERS` into `run_batch`.
  `JobCancelled` subclasses the core `RunCancelled` so cancels propagate out
  of batches. `_Progress` is thread-safe and **batch-aware**: batch progress
  %% comes only from the `site_done [done/N]` counter (per-cell %% from
  concurrent sweeps would jitter); finished sites stream into `result_json`
  for the live per-site checklist.
- **Schema** (`web/db.py`) — v2; migrations are additive
  (`CREATE TABLE IF NOT EXISTS` + `PRAGMA table_info`-guarded
  `ALTER TABLE ADD COLUMN`), gated on `PRAGMA user_version`. `jobs` carries
  nullable `site_id`/`batch_id` provenance (`ON DELETE SET NULL`).
- **Keep uvicorn at `--workers 1`** — workers are in-process threads and
  SQLite has one writer.

Rules an agent must follow when touching this layer:

1. **Never hard-code colours.** All palette values live in
   `src/wem_solar_bess_optimiser/branding.py` — the web tokens
   (`/static/tokens.css` is rendered from it) and the report/xlsx/PDF
   exporters (`io/exporters.py`, `batch.py` summaries) consume it. Use
   `hex6()` for openpyxl (bare `RRGGBB`).
2. **Thread-safety**: the active price-list FY in `cost_stack/network.py`
   is **thread-local** (`use_price_list_fy`) because parallel site threads
   replay different FYs concurrently. Any new module-level mutable state on
   a sweep code path must be thread-local or locked.
3. Site dirs must keep exactly one load file; standing-data dict keys are
   the `SiteStandingData` field names (`tni`,
   `distance_to_substation_km`, `voltage`, `cmd_kVA`,
   `assumed_power_factor`) so `SiteStandingData(**d)` round-trips.
4. Tests live in `tests/web/` (`test_sites`, `test_batches`,
   `test_parallel`, `test_migration`, e2e smoke) — run them for any web or
   batch-engine change.

## Things an agent should always check

1. **Coverage**: refuse to size on <12 months of data. The library raises if so.
2. **Tariff `chosen` is non-empty.** When empty, surface the candidate
   filter reasons to the user before sizing.
3. **Network charges contribute >0** in the cost stack output — a $0 network
   total means a stale or missing vendored price list.
4. **Renewable %** ∈ [0, 100] and **NPV / IRR finite** in every sweep config.
5. **IRCR capacity MW** is **non-negative**. Zero is valid (no demand in the
   AEMO hot-season weekday 17–19h window — typical for day-shift industrial
   loads). The anomaly-check WARN flags this rather than FAIL.

`wem-sizer anomaly-check --load <PATH>` runs all of the above and more.

## Default tunables (override before sizing if relevant)

- Project life: **20 years**. Override via `--project-life-years N` or
  the `WEM_PROJECT_LIFE_YEARS` env var on the integration test.
- Discount rate: **10.5 %** real. Edit `FinanceConfig.discount_rate`.
- Solar yield: **1650 kWh/kW/yr** synthetic. Override with a user CSV, the
  Helioscope azimuth library (`solar_base_data/<deg>/`), or
  `inputs/solar_profiles/*.csv`.
- Solar azimuth: **0° (North)**. Override via `--azimuth N` (CLI) or in the
  TUI. Tools snap to the nearest 10° folder available.
- Coupling topology: **AC**. Override with `--coupling DC` for DC-coupled
  systems (charge from solar bypasses one inverter conversion).
- Solar degradation: **0.5 %/yr**.
- BESS RTE: **92 %** round-trip (one-way η = √0.92 ≈ 0.959).
- BESS SoC bounds: **10 % – 90 %** (80 % usable).
- BESS degradation: **2 %/yr**.
- Power factor: **0.9**. Override on the site / CLI flag.
- Solar/BESS sweep step: **50 kW** / **50 kWh**.
- Balance-of-system (BoS) fixed charge: **$20,000** — applied only when a
  non-trivial system is installed, so the no-renewables baseline NPV is $0.
- Default WP network tariff (fallback only): **RT36**. The selector normally
  picks the cheapest tariff from the auto-pool — RT36 is the fallback when
  no tariff fits the eligibility envelope.

## Tariff auto-selection pool

Only these tariffs are considered by the cheapest-tariff picker, subject to
the eligibility envelope on each:

| Tariff | Voltage | Demand-billed | Eligibility |
| --- | --- | --- | --- |
| RT2 | LV | yes | non-res up to 1500 kVA |
| RT5 | LV | yes | up to 1500 kVA, pricing tiered |
| RT6 | HV | yes | up to 1500 kVA, pricing tiered |
| RT7 | HV | yes | min 1000 kVA, **opt-in only** (zone-substation TNI) |
| RT8 | HV | yes | min 1000 kVA, **opt-in only** (zone-substation TNI) |
| RT14 | LV | no | up to 1500 kVA |
| RT34 | LV | no | unbounded, pricing tiered by kVA |
| RT35 | LV | no | unbounded, pricing tiered by kVA |
| RT36 | LV | yes | unbounded, pricing tiered by kVA |
| RT37 | LV | yes | unbounded, pricing tiered by kVA |

Other RT codes (RT1, RT3, RT4, RT9, RT10, RT13, RT15-RT22, RT38-RT41) are
**known but excluded** from the standard auto-selection pool and appear in
the report's tariff alternatives table with reason `"not in standard
auto-selection set"`. Users can still pass them explicitly via
`--tariff <CODE>` (the network calc supports every RT in the vendored
price list).

## Things that will surprise you

- **`.csv`-named NEM12 files** are common from energy retailers. The loader
  sniffs the first line for `100,NEM12,...` so don't rely on extension.
- Western Power's RT5 fixed-charge ladder embeds the previous-tier total in
  the higher-tier `fixed_c_per_day`. A 147 kVA peak uses tier-1 ($211/day);
  a 500 kVA peak uses tier-2 ($304/day) and only pays the demand rate above
  300 kVA. The current code uses the first matched tier — agents recommending
  sizing decisions near tier boundaries should call this out.
- **IRCR shave caps at ~77 % of `BESS_kW × TDL × Total`** at default
  duration. The rule-based dispatcher fair-shares discharge across the
  four in-window 30-min slots (17:00, 17:30, 18:00, 18:30) so the *median*
  of the top-12 cap-year peaks falls — but a default 2h-duration BESS
  (`bess_c_rate = 0.5`, so `power_kW = 0.5 × energy_kWh`) is energy-bound:
  usable AC = `0.8 × η × E_kWh` spread across 4 slots ≈ `0.77 × P_kW`
  per slot. For full `P_kW × ratios` shave, lengthen duration via
  `OptimiserConfig.bess_c_rate` (`0.25` → 4h). The `bess_c_rate` knob is
  **API/YAML only — not exposed on the CLI yet.**
- **A battery with no solar can be NPV-positive.** With grid charging the LP
  fills the battery off-peak and empties it into the Hot-Season 17:00-19:00
  window, so IRCR savings no longer depend on solar surplus. The LP has no
  cycling cost, so it will also take small time-of-use spreads (cycle counts
  above one a day are possible); `--no-grid-charge` reproduces the
  solar-only behaviour.
- Network charges for a financial year with no vendored price list are the
  **latest list's full tariff calculation escalated at 2.5 %/yr** (flagged
  `fallback` in `methodology.network_per_fy`). In a 20-year replay that is
  every year from FY2028.
- "Year-N savings declining" is **not** a safe assertion — YAML energy
  escalation (default 2.5 %/yr) often outpaces solar degradation (0.5 %/yr).
- **Payback** uses real cashflow-stream crossover with interpolation. It will
  differ from `capex / yr-1 savings` because (a) it accounts for opex and
  (b) it uses the escalating + degrading cashflow stream rather than a
  constant-cashflow assumption.
- A load profile that begins **before** the YAML's base FY uses
  symmetric back-escalation (same rate, reversed) — the loader does not raise.
- The selector picks the **last-interval FY** for tariff costing, then falls
  back to the latest vendored FY if that one isn't on disk, so a 12-month
  window straddling two FYs doesn't silently default to the fallback tariff.
