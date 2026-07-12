# Solar + BESS Sizing Optimiser for WEM (SWIS)
## Build Specification for Claude Code

**Target repo:** layer on top of `dlinhle/wem-electricity-price-calculator` (Python package `wp_tariff_calculator`).
**New package name:** `wem_solar_bess_optimiser` (sibling package; do not modify upstream calculator unless noted in §11).
**Primary deliverable:** a Textual-based TUI that ingests a load profile, builds a full WEM grid-import cost stack, and sizes solar + BESS to either (a) maximise NPV savings or (b) maximise renewable penetration subject to an IRR floor.

---

## 0. Reading guide for the implementing agent

Implement in the order given. Each section ends with **Acceptance criteria** — do not move on until they pass. Section 11 lists upstream bugs in `wp_tariff_calculator` that must be patched (via monkey-patch or a thin wrapper module) before downstream work will function correctly. Read §11 first.

---

## 1. Scope and high-level architecture

### 1.1 What it does
1. Loads a load profile (NEM12 v2 or generic time-series CSV) at 30-minute resolution.
2. Loads a solar generation profile (user-supplied normalised profile, PVGIS, or NASA POWER).
3. Builds an **import cost stack** at 30-minute resolution combining:
   - Western Power network charges (via `wp_tariff_calculator`)
   - Wholesale or retail energy ($/MWh, TOU or custom)
   - LGC pass-through (LRET % × LGC price)
   - STC pass-through (SRES % × STC price)
   - AEMO Reserve Capacity (via IRCR — actual 12-peak allocation, or a synthetic proxy)
   - AEMO Essential System Services (ESS, formerly Ancillary Services)
   - AEMO Market Fees
   - Optional "100% renewable" product (premium $/MWh adder, or "free power" windows)
   - DLF and TLF applied to volumetric components
4. Models BESS dispatch under two strategies (rule-based and perfect-foresight LP) and **compares** them.
5. Searches the (solar kW, BESS kW, BESS kWh) decision space for the configuration that maximises NPV savings vs no-system **OR** maximises renewable penetration subject to a minimum IRR.
6. Renders results in a Textual TUI; exports CSV + HTML + PDF.

### 1.2 Package layout
```
wem_solar_bess_optimiser/
├── pyproject.toml
├── README.md
├── src/wem_solar_bess_optimiser/
│   ├── __init__.py
│   ├── tui/                    # Main optimiser Textual app (§8)
│   │   ├── app.py
│   │   ├── screens/
│   │   │   ├── home.py
│   │   │   ├── load_input.py
│   │   │   ├── solar_input.py
│   │   │   ├── cost_stack.py
│   │   │   ├── bess_config.py
│   │   │   ├── optimiser.py
│   │   │   └── results.py
│   │   └── widgets/            # custom widgets (input grids, plots-as-ascii, etc.)
│   ├── tui_yaml/               # Cost-stack YAML editor TUI (§8B)
│   │   ├── app.py              # entry point: wem-yaml-editor
│   │   ├── screens/
│   │   │   ├── editor.py
│   │   │   ├── side_by_side.py
│   │   │   └── validation_modal.py
│   │   └── widgets/
│   │       ├── yaml_tree.py
│   │       ├── series_editor.py
│   │       ├── tou_window_list.py
│   │       ├── resolved_preview.py
│   │       └── status_bar.py
│   ├── io/
│   │   ├── nem12.py            # NEM12 v2 parser
│   │   ├── timeseries.py       # generic CSV loader
│   │   ├── pvgis.py            # PVGIS API client
│   │   ├── nasa_power.py       # NASA POWER API client
│   │   └── exporters.py        # CSV / HTML / PDF
│   ├── cost_stack/
│   │   ├── __init__.py
│   │   ├── stack.py            # orchestrator → 30-min $ DataFrame
│   │   ├── network.py          # wraps wp_tariff_calculator
│   │   ├── energy.py           # TOU / custom energy
│   │   ├── lgc.py
│   │   ├── stc.py
│   │   ├── ircr.py             # AEMO Reserve Capacity, 12-peak + synthetic
│   │   ├── ess.py              # ESS
│   │   ├── market_fees.py
│   │   ├── renewable_product.py
│   │   └── losses.py           # DLF × TLF
│   ├── solar/
│   │   ├── model.py            # DC→AC, clipping, derate, degradation
│   │   └── profile.py          # normalise to kWh-per-kW at 30-min
│   ├── bess/
│   │   ├── model.py            # state model: SoC, RTE, AC vs DC coupling
│   │   ├── dispatch_rule.py    # rule-based heuristic
│   │   ├── dispatch_lp.py      # perfect-foresight LP (linopy or PuLP)
│   │   └── degradation.py
│   ├── optimiser/
│   │   ├── year1.py            # year-1 evaluation (dispatch + cost stack)
│   │   ├── replay.py           # project-life replay using year-1 dispatch pattern
│   │   ├── sweep.py            # scenario sweep — default sizing strategy
│   │   ├── search.py           # LP + Bayesian (optional alternatives)
│   │   ├── objective.py        # NPV-savings & renewable-penetration-with-IRR
│   │   └── finance.py          # NPV, IRR, payback
│   ├── domain/
│   │   ├── types.py            # dataclasses / TypedDicts for all entities
│   │   └── constants.py        # SWIS defaults, regulated rates 2024-25
│   ├── api.py                  # public Python API façade (CLI, web, agents)
│   ├── cli.py                  # JSON CLI: wem-sizer
│   ├── batch.py                # batch driver: dir-scan or BatchProject specs (§17.4)
│   ├── branding.py             # canonical palette — single colour source (§17.6)
│   ├── web/                    # self-hosted web app: wem-web (§17)
│   │   ├── app.py              # FastAPI factory + lifespan (worker pool, prune)
│   │   ├── config.py           # env-driven Settings incl. parallelism knobs
│   │   ├── db.py               # SQLite schema v2 + guarded migrations
│   │   ├── auth.py             # argon2 + DB-backed sessions
│   │   ├── jobs.py             # worker pool, WorkerBudget wiring, executors, prune
│   │   ├── sites.py            # Site service (import, standing data, delete guards)
│   │   ├── batches.py          # Batch service (membership, run manifests)
│   │   ├── uploads.py          # staging, NEM12 sniff/NMI listing, bulk extraction
│   │   ├── assumptions.py      # versioned cost-stack YAML service
│   │   ├── routes/             # auth, sites, batches, jobs, assumptions, admin
│   │   ├── templates/          # Jinja2 + HTMX partials
│   │   └── static/             # app.css (token-driven), htmx.min.js
│   └── utils/
│       ├── intervals.py        # 30-min alignment, TZ, leap day, DST safety
│       ├── calendar_map.py     # deterministic weekday-preserving date mapping
│       ├── concurrency.py      # WorkerBudget (atomic multi-permit), RunCancelled
│       └── logging.py
└── tests/
    ├── unit/                   # each module
    ├── integration/            # end-to-end on a small synthetic load
    ├── web/                    # web app: sites/batches/parallel/migration/e2e
    └── fixtures/
```

### 1.3 Runtime
- Python ≥ 3.11.
- Dependencies: `textual`, `rich`, `pandas`, `numpy`, `linopy` **or** `pulp` (use `linopy` — it's faster on the LP we need), `pyarrow`, `scipy`, `httpx`, `pydantic`, `pyyaml`, `ruamel.yaml` (used by the YAML editor TUI for comment-preserving round-trips — see §8B.5), `reportlab` (PDF), `jinja2` (HTML), `plotly` (charts embedded in HTML), `matplotlib` (for PDF charts), and `wp_tariff_calculator` (install in editable mode from a local path or `pip install -e ./wp_tariff_calculator`).
- All long-running operations (LP solve, PVGIS fetch) must run in a Textual `worker` so the UI stays responsive.
- The `[web]` extra adds `fastapi`, `uvicorn`, `python-multipart`, `argon2-cffi`, `highspy` for the self-hosted web app (§17).

### 1.4 Acceptance criteria
- `pip install -e .` succeeds.
- `wem-optimiser` console script launches the main optimiser Textual app.
- `wem-yaml-editor` console script launches the cost-stack YAML editor TUI (§8B).
- `pytest` runs and unit tests pass (initially with placeholder modules and TODOs).

---

## 2. Domain types (`domain/types.py`)

Use `pydantic` v2 models so we get validation, JSON serialisation for project save/load, and clean defaults. Every numeric field is in SI-ish units stated below.

```python
class SiteStandingData(BaseModel):
    tni: str                              # e.g. "WMUR"
    distance_to_substation_km: float
    voltage: Literal["LV", "HV"]
    customer_type: Literal["residential", "non-residential"]
    current_tariff: str                   # e.g. "RT5"
    cmd_kVA: Optional[float] = None       # RT7/RT8 only
    dlf: float = 1.05                     # default if unknown
    tlf: float = 1.00                     # default if unknown
    assumed_power_factor: float = 0.9

class LoadProfile(BaseModel):
    # 30-min DatetimeIndex (tz-naive, AWST). columns: kWh, optional kVArh_import / kVArh_export / kVAh_import / kVAh_export.
    # Stored as pandas DataFrame in-memory; this model holds metadata only.
    nmi: Optional[str] = None
    suffix: Optional[str] = None
    start: datetime
    end: datetime
    interval_minutes: int = 30
    source: Literal["nem12", "csv"]

class SolarConfig(BaseModel):
    dc_kw: float                          # nameplate DC
    inverter_kw: float                    # AC
    coupling: Literal["AC", "DC"]
    degradation_pct_per_year: float = 0.5
    soiling_and_other_derate: float = 0.97
    profile_source: Literal["user_csv", "pvgis", "nasa_power"]
    location_lat: Optional[float] = None  # required for PVGIS / NASA POWER
    location_lon: Optional[float] = None
    tilt_deg: Optional[float] = None      # default = abs(lat)
    azimuth_deg: Optional[float] = 0.0    # 0 = equator-facing (north in S. hemi → -180 in PVGIS convention; handle in client)
    # derived at runtime:
    @property
    def dc_ac_ratio(self) -> float: return self.dc_kw / self.inverter_kw

class BESSConfig(BaseModel):
    power_kw: float                       # AC inverter rating (or DC link if coupling=DC)
    energy_kwh: float                     # usable energy after DoD limit
    rte_one_way: float = 0.92             # √(round-trip); 0.92 ≈ 84.6% RTE
    coupling: Literal["AC", "DC"]
    soc_min: float = 0.05                 # fractional
    soc_max: float = 0.95
    initial_soc: float = 0.5
    degradation_pct_per_year: float = 2.0
    augmentation_year: Optional[int] = None      # if set, restore capacity to 100% at this project year
    augmentation_capex_per_kwh: float = 0.0      # AUD/kWh restored; default $0, user-overridable
    export_allowed: bool = True
    export_cap_kw: Optional[float] = None        # if None and export_allowed, no cap

class CostStackInputs(BaseModel):
    """All non-network cost inputs. Each numeric input is a *time series* keyed by
    the appropriate calendar convention (see §5A). The YAML loader (§5A.3) populates
    these from the user's vendored config; this model is the in-memory shape only."""
    energy_pricing: "EnergyPricing"
    export_pricing: "ExportPricingConfig"   # feed-in $/MWh; default $0 flat (see §5.2A)
    lgc: "LGCConfig"
    stc: "STCConfig"
    ircr: "IRCRConfig"
    ess: "ESSConfig"
    market_fees: "MarketFeesConfig"
    renewable_product: Optional["RenewableProductConfig"] = None
    losses: "LossesConfig"
    apply_dlf_tlf_to_volumetric: bool = True

# --- time-series primitives (see §5A) ---

class FYRateSeries(BaseModel):
    """A rate that varies by financial year (1 Jul – 30 Jun).
    Key = FY-ending year (e.g. 2026 means FY25-26, i.e. 1 Jul 2025 – 30 Jun 2026)."""
    by_fy_end: dict[int, float]            # {2026: 95.0, 2027: 98.0, ...}
    escalation_rate_pct: float = 2.5        # applied to last known FY for years beyond horizon
    unit: str                               # documentation only, e.g. "$/MWh"

class CYRateSeries(BaseModel):
    """A rate that varies by calendar year (1 Jan – 31 Dec)."""
    by_cy: dict[int, float]                 # {2025: 30.0, 2026: 28.0, ...}
    escalation_rate_pct: float = 0.0
    unit: str

class CapYearRateSeries(BaseModel):
    """A rate that varies by capacity year (1 Oct – 30 Sep).
    Key = capacity-year-ending year (e.g. 2026 = 1 Oct 2025 – 30 Sep 2026)."""
    by_cap_year_end: dict[int, float]
    escalation_rate_pct: float = 3.0
    unit: str

# --- cost-stack components, now using series ---

class EnergyPricing(BaseModel):
    # Supported modes: tou_peak_offpeak (2-part) and tou_custom (3+ parts).
    # 'flat' is supported as a degenerate single-window case but rarely used.
    # 'spot_pass_through' was considered but rejected (§5.2.1): the tool does not
    # accept user-supplied 30-min spot forecasts. All energy pricing is TOU-with-escalation.
    mode: Literal["flat", "tou_peak_offpeak", "tou_custom"]
    # For 'flat': single FY series of $/MWh.
    flat_rate_fy: Optional[FYRateSeries] = None
    # For TOU: list of windows, each with its own FY-keyed rate series.
    # Use 2 windows for tou_peak_offpeak (peak + off-peak catch-all);
    # use 3+ windows for tou_custom (e.g. peak + shoulder + off-peak).
    tou_windows: Optional[list["TOUWindowSeries"]] = None

class TOUWindowSeries(BaseModel):
    name: str
    start_hhmm: str
    end_hhmm: str
    days_of_week: Literal["weekdays", "weekends", "all"]
    rate_fy: FYRateSeries                   # rate per FY for this TOU window

class LGCConfig(BaseModel):
    # LRET RPP (Renewable Power Percentage) — calendar year basis.
    rpp_pct_cy: CYRateSeries                # {2025: 18.96, 2026: 18.5, ...}
    spot_price_cy: CYRateSeries             # $/certificate, CY basis

class STCConfig(BaseModel):
    # SRES STP (Small-scale Technology Percentage) — calendar year basis.
    stp_pct_cy: CYRateSeries
    spot_price_cy: CYRateSeries
    phaseout_year: int = 2031               # SRES legislated end; CY series after this returns 0

class IRCRConfig(BaseModel):
    """See §5.4.5 for the canonical definition. Summary: mode (actual_12_peak |
    window_proxy), AEMO CSV URL + cache TTL, three per-cap-year scalar series
    (tdl_ratio_cap, total_ratio_cap, rcp_dollars_per_mw_year_cap), and Mode B
    window-override knobs. The default mode is actual_12_peak."""
    # Definition deferred to §5.4.5 to avoid duplication.

class ESSConfig(BaseModel):
    rate_per_mwh_fy: FYRateSeries           # AEMO ESS, FY basis

class MarketFeesConfig(BaseModel):
    rate_per_mwh_fy: FYRateSeries           # AEMO Market Fees, FY basis

class RenewableProductConfig(BaseModel):
    mode: Literal["premium_all_imports", "free_power_window"]
    premium_per_mwh_fy: Optional[FYRateSeries] = None
    free_windows: Optional[list["TOUWindowSeries"]] = None   # rate field ignored

class LossesConfig(BaseModel):
    # DLF and TLF can change annually; FY basis (loss factors registered per FY).
    dlf_fy: FYRateSeries                    # unit: dimensionless (e.g. 1.05)
    tlf_fy: FYRateSeries

class FinanceConfig(BaseModel):
    project_life_years: int = 25
    discount_rate: float = 0.105            # 10.5% pre-tax nominal. Pre-tax matches the
                                            # pre-tax nominal cash flows (no depreciation
                                            # tax shield is modelled — see §13).
    # NB: legacy *_escalation fields are REMOVED. Escalation is now per-cost-item in
    # the rate series above. Only capex/opex escalation remain here, applied to AUD
    # values denominated in the project's base FY.
    capex_solar_per_kw: float = 1600.0      # $/kW DC, equivalent to $1.60/W, before STC discount
    capex_bess_per_kwh: float = 500.0
    capex_bess_per_kw: float = 250.0
    capex_bos_fixed: float = 20_000.0
    opex_solar_per_kw_year: float = 15.0
    opex_bess_per_kwh_year: float = 8.0
    opex_escalation_pct: float = 2.5        # general CPI on opex
    # Small-scale capex discounts (see §7.5A). Solar is threshold-gated: applied
    # only to systems strictly <100 kW, flat $/kW, phasing out in CY equal to
    # stc.phaseout_year. BESS follows the CER Cheaper Home Batteries Program
    # tapered STC deeming schedule (see §7.5A / optimiser/finance.py); the
    # FinanceConfig field is the assumed STC certificate price used to value the
    # earned certificates. Set to 0.0 to disable.
    solar_stc_discount_per_kw: float = 250.0     # $/kW DC for solar systems <100 kW ($0.25/W)
    bess_stc_price_per_certificate: float = 37.0 # $/STC; BESS rebate = earned STCs × this
    base_fy_end: int = 2026                 # all real $ in inputs are denominated as of this FY

# Export pricing (feed-in) lives in the cost-stack YAML as a separate FY series.
# Defaults to $0/MWh (no export revenue assumed); user can supply any non-zero value.
# Schema attached to CostStackInputs:
class ExportPricingConfig(BaseModel):
    feed_in_per_mwh_fy: FYRateSeries        # default $0 flat across all FYs

class OptimiserConfig(BaseModel):
    objective: Literal["max_npv_savings", "max_renewable_with_min_irr"]
    min_irr_for_renewable_obj: float = 0.10
    # Default search strategy is "sweep" — a Cartesian-product scenario sweep over
    # solar × BESS at user-defined ranges and steps, evaluated on YEAR 1 only.
    # See §7.3 for "lp" and "bayesian" alternatives.
    search_strategy: Literal["sweep", "lp", "bayesian"] = "sweep"

    # Sweep ranges (used when search_strategy == "sweep"):
    solar_kw_range: tuple[float, float, float] = (0, 1000, 50)    # (min, max, step)
    bess_kwh_range: tuple[float, float, float] = (0, 2000, 100)
    bess_power_strategy: Literal["fixed_c_rate", "fixed_kw", "sweep"] = "fixed_c_rate"
    bess_c_rate: float = 0.5                                       # power_kw = energy_kwh × c_rate
    bess_kw_range: Optional[tuple[float, float, float]] = None     # only when bess_power_strategy="sweep"
    dc_ac_ratio: float = 1.3                                       # fixed during sweep
    # If you need to sweep DC:AC ratio too, run multiple sweeps from the TUI and compare.

    # Dispatch strategy used INSIDE year-1 evaluation:
    sizing_dispatch: Literal["rule", "lp"] = "rule"

    # Stage-2 settings:
    stage2_top_n: int = 20                                         # configs to promote to project-life finance
    stage2_dispatch: Literal["rule", "lp", "match_sizing"] = "match_sizing"

    max_workers: int = 4
```

**Acceptance criteria**: all models instantiate with defaults; JSON round-trip preserves values.

---

## 3. Load profile ingestion

### 3.1 NEM12 v2 parser (`io/nem12.py`)
The WA NEM12 dialect is identical to the AEMO national format. Implement record handlers for:

- `100` — Header (capture version).
- `200` — NMI data details: NMI, NMI configuration, suffixes, meter serial, register, **`UOM`** (kWh / kVArh / kVAh), interval length.
- `300` — Interval data: date + 48 or 96 readings + quality flag + reason code.
- `400` — Interval event records (quality overrides).
- `500` — B2B details (skip).
- `900` — End.

Behaviour:
- A file may contain **multiple NMIs and multiple suffixes**. Group by `(nmi, suffix)`. Suffix conventions:
  - `E*` — active import (kWh)
  - `B*` — active export (kWh)
  - `Q*` — reactive import (kVArh), pairs with E
  - `K*` — reactive export (kVArh), pairs with B (**not** controlled load)
  - `T*` — apparent import (kVAh), measured; used directly when present
- If both `E*` and `B*` exist, **net consumption = ΣE − ΣB** is the default load (offer toggle to keep gross import).
- If `Q*` exists, populate `kVArh_import`. If `K*` exists, populate `kVArh_export`.
- If `T*` exists, populate `kVAh_import` directly. Otherwise derive per-interval from `sqrt(E² + Q²)` when Q is available. `kVAh_export = sqrt(B² + K²)` when both B and K exist.
- Honour `UOM` — convert Wh → kWh if needed.
- Honour interval length (15, 30, 60 min): always resample to 30 min by mean for downstream (consumption is already energy per interval — sum for 15→30, divide for 60→30 → 60/2). Spell this out in the docstring; getting it wrong silently doubles everyone's bill.
- Quality flags: log counts of `A`, `S`, `F`, `V`, `N`, `E` per NMI; warn if >5% non-`A`.
- Time zone: store as **tz-naive AWST** (UTC+8, no DST). NEM12 timestamps are local; in WA that is AWST and DST is not observed, so this is straightforward — but assert no daylight saving by checking for absent timestamps in Oct or duplicates in Apr.
- Output: `pandas.DataFrame` with DatetimeIndex (30-min) and required column `kWh` plus optional reactive/apparent side columns: `kVArh_import`, `kVArh_export`, `kVAh_import`, `kVAh_export`. Downstream code reads `kWh` and may read the side columns for demand calcs.

### 3.2 Generic CSV (`io/timeseries.py`)
- Required columns: `Interval_Start` (parseable datetime), `kWh`. Optional: `kVArh`.
- Resample / forward-fill gaps with explicit user prompt — do not silently fill.
- Validate monotonic increasing index; raise on duplicates.

### 3.3 Year-1 coverage check

After parsing, the loader must confirm the profile spans **at least 12 months of contiguous data** (within configurable tolerance for gaps — default ≤2%). If less, raise a clear error explaining that sizing optimisation requires a full year. The TUI surfaces this as a blocker on the Load Input screen with the message "*Need at least 12 months of load data for sizing optimisation. Got X months.*"

If the profile spans more than 12 months: select the most recent complete 12-month block by default; surface other choices (most recent calendar year, most recent FY) in the TUI.

### 3.4 Calendar mapping to project year 1 (`utils/calendar_map.py`)

After the 12-month source window is selected, the loader builds a **calendar map** from source dates to project-year-1 dates using the deterministic weekday-preserving algorithm in §7.2.2. The map is built at load time (not at optimisation time) because:

- It depends only on the load profile and the project start date — neither changes during the sweep.
- It's used by both the year-1 evaluation (§7.3) and project-life replay (§7.5).
- Building it early lets the TUI display a preview ("*Source date X → Year-1 date Y*") so the user can sanity-check before running the sweep.

The map is stored on the `LoadProfile` model and written to `outputs/<run>/calendar_map.csv` for every run.

### 3.5 Acceptance criteria
- Parser ingests the AEMO sample NEM12 (provide one in `tests/fixtures/nem12_sample.dat`) and produces a DataFrame whose sum matches the file's summed 300-record values to within 0.001 kWh.
- The repo's existing `tests/sample_energy_interval_data.csv` loads via the generic loader and feeds straight into `wp_tariff_calculator.calculate_tariff_cost(df, standing_data, "RT5")` without modification — i.e., the same total network cost as the repo's own tests.
- A 10-month sample is rejected with a clear error message.
- A 13-month sample selects the most recent 12 months by default.
- The calendar map produced at load time is identical to one rebuilt independently with the same inputs.

---

## 4. Solar generation modelling

### 4.1 Profile sources (`solar/profile.py`)
Produce a **normalised generation profile** (kWh per installed kW-DC per 30-min interval) aligned to the load profile's DatetimeIndex. User picks one:

1. **`user_csv`** — columns `Interval_Start`, `kWh_per_kW`. Validate sum is plausible (typical Perth: 1500–1800 kWh/kW/yr; warn outside 1000–2200).
2. **`pvgis`** — call PVGIS-SARAH3 hourly TMY endpoint at `https://re.jrc.ec.europa.eu/api/v5_3/seriescalc` with params: `lat`, `lon`, `peakpower=1`, `loss=0` (we apply losses ourselves), `outputformat=json`, `pvcalculation=1`, `mountingplace=free`, `optimalangles=0`, `angle=<tilt>`, `aspect=<azimuth>`. Returns hourly kWh per 1 kWp. Interpolate hourly → 30-min by **constant within hour ÷ 2** (energy split).
3. **`nasa_power`** — call `https://power.larc.nasa.gov/api/temporal/hourly/point` with `parameters=ALLSKY_SFC_SW_DWN,T2M`, compute simple POA via cosine projection (single-axis = none, fixed tilt) using `pvlib`-style equations *inline* (do not pull `pvlib` unless the user explicitly asks — keep deps light). Use a year of data, repeat for project life. Document the simplification: this is meant as a *fallback* when PVGIS is unavailable.

For PVGIS/NASA POWER, cache the response under `~/.cache/wem-optimiser/{source}-{lat:.4f}-{lon:.4f}-{tilt}-{az}.parquet` so repeated runs are instant.

### 4.2 System model (`solar/model.py`)
Given `SolarConfig` and a normalised profile:

1. Scale by `dc_kw` → DC energy per interval.
2. Apply `soiling_and_other_derate` (multiplicative).
3. Apply degradation: in year *y*, multiply by `(1 - degradation_pct/100)**y`.
4. **Clip at inverter rating** for AC-coupled systems: `ac_kwh_per_interval = min(dc_kwh × inverter_eff, inverter_kw × interval_hours)`. Use `inverter_eff = 0.98` constant by default. For DC-coupled, clipping happens *after* BESS charging (see §6).
5. Return AC generation series at 30-min for the full project life (year-by-year — generate one year of profile, then loop with degradation).

### 4.3 Acceptance criteria
- A 100 kW-DC / 100 kW-AC Perth system using PVGIS produces 145–185 MWh in year 1 (sanity sense-check; do not hard-fail outside this band, just warn).
- A 1.5 DC:AC ratio causes annual clipping losses between 1% and 6% (sense-check).
- Year-25 output is degradation-correct: `output_year_25 = output_year_1 × (1 - 0.005)**24`.

---

## 5A. Time-series pricing inputs and the YAML config

Every non-network cost input is a **time series**, not a scalar. Three calendar conventions apply, depending on how the relevant scheme is administered:

| Convention | Period | Key | Used for |
|---|---|---|---|
| **Financial year (FY)** | 1 Jul Y−1 → 30 Jun Y | `fy_end = Y` | Network tariffs (auto, from vendored xlsx); energy ($/MWh, all TOU windows or flat); ESS; AEMO market fees; renewable-product premium; DLF; TLF |
| **Calendar year (CY)** | 1 Jan Y → 31 Dec Y | `cy = Y` | LGC spot price; LRET RPP (%); STC spot price; SRES STP (%) |
| **Capacity year (Cap)** | 1 Oct Y−1 → 30 Sep Y | `cap_year_end = Y` | WEM Reserve Capacity Price (RCP, $/MW/yr) |

Network prices follow FY automatically because Western Power publishes them by FY (§10A vendored xlsx files); the user does not edit these. **All other inputs come from a single YAML config file** with a schema-validated shape (§5A.2).

### 5A.1 Resolution algorithm: which year applies to a 30-min interval?

For any timestamp `t` (tz-naive AWST) and any series, resolve the applicable bucket:

```python
def fy_end_for(t: pd.Timestamp) -> int:
    # FY ending 30 June; e.g. 1 Jul 2025 → FY ending 30 Jun 2026 → 2026
    return t.year + 1 if t.month >= 7 else t.year

def cy_for(t: pd.Timestamp) -> int:
    return t.year

def cap_year_end_for(t: pd.Timestamp) -> int:
    # Capacity year ending 30 Sep; e.g. 1 Oct 2025 → cap year ending 30 Sep 2026 → 2026
    return t.year + 1 if t.month >= 10 else t.year
```

Then for each series:

```python
def resolve_rate(series, key: int) -> float:
    table = series.by_fy_end  # or .by_cy / .by_cap_year_end
    if key in table:
        return table[key]
    max_known = max(table)
    if key <= min(table):
        # Below forecast horizon — should not happen for project starts ≥ first key.
        raise ValueError(f"Key {key} predates forecast horizon (earliest {min(table)})")
    # Escalate from the last forecast year at the series' own escalation rate.
    years_beyond = key - max_known
    return table[max_known] * (1 + series.escalation_rate_pct / 100) ** years_beyond
```

**Crucial invariants:**
- Escalation **compounds annually** from the **last forecast year present in the YAML** (not from the project base year). This means a YAML with 5 years of forecast and then escalation gives the user explicit control over the early/known years and a fall-through for the long tail.
- The forecast horizon for each series is independent. RCP might be forecast 10 years, LGC 5, energy 3 — that's fine.
- Below-horizon lookups (project starts earlier than the YAML's first key) raise; the YAML must cover the project start year for every series.
- For escalation = 0, the rate is held flat at the last forecast value.

### 5A.2 YAML schema (`wem_solar_bess_optimiser/data/cost_stack_template.yaml`)

Shipped as a template; user copies and edits. The schema is validated on load using `pydantic` plus a custom check that every series covers the project window (start FY/CY/Cap-year through `project_life_years` beyond, *modulo escalation*).

```yaml
# wem-solar-bess-optimiser : cost stack template
# All AUD. All series keys are integer years (the *ending* year for FY and Cap-year).
# Escalation applies to years beyond the last forecast key in each series.

schema_version: 1
metadata:
  name: "WA-C&I baseline FY26"
  description: "Default SWIS C&I cost stack for FY25-26 commencement."
  prepared_by: "<author>"
  prepared_at: "2025-10-01"
  base_fy_end: 2026                       # matches FinanceConfig.base_fy_end

# ---------------------------------------------------------------------------
# ENERGY — FY basis, $/MWh
# ---------------------------------------------------------------------------
energy:
  mode: "tou_peak_offpeak"                # flat | tou_peak_offpeak | tou_custom

  # used only when mode == "flat"
  flat_rate_fy:
    unit: "$/MWh"
    escalation_rate_pct: 2.5
    by_fy_end:
      2026: 110.0
      2027: 115.0
      2028: 118.0

  # used when mode == "tou_peak_offpeak" or "tou_custom"
  # 2 windows for tou_peak_offpeak; 3+ windows for tou_custom.
  tou_windows:
    - name: "peak"
      start_hhmm: "15:00"
      end_hhmm: "21:00"
      days_of_week: "weekdays"
      rate_fy:
        unit: "$/MWh"
        escalation_rate_pct: 2.5
        by_fy_end:
          2026: 180.0
          2027: 188.0
          2028: 195.0
    - name: "off-peak"
      start_hhmm: "00:00"
      end_hhmm: "24:00"
      days_of_week: "all"                 # catch-all; peak overrides
      rate_fy:
        unit: "$/MWh"
        escalation_rate_pct: 2.5
        by_fy_end:
          2026: 75.0
          2027: 77.0
          2028: 79.0

# ---------------------------------------------------------------------------
# EXPORT PRICING (feed-in) — FY basis, $/MWh. See §5.2A.
# Default $0 (no feed-in revenue assumed). Override with your negotiated rate.
# ---------------------------------------------------------------------------
export_pricing:
  feed_in_per_mwh_fy:
    unit: "$/MWh"
    escalation_rate_pct: 0.0
    by_fy_end:
      2026: 0.0
      2027: 0.0
      2028: 0.0

# ---------------------------------------------------------------------------
# LGC — CY basis. Flat 16.67% RPP and $2/cert through CY2030, zero from CY2031.
# ---------------------------------------------------------------------------
lgc:
  rpp_pct_cy:
    unit: "%"
    escalation_rate_pct: 0.0              # held flat; CER publishes annually
    by_cy:
      2025: 16.67
      2026: 16.67
      2027: 16.67
      2028: 16.67
      2029: 16.67
      2030: 16.67
      2031: 0.0                           # LRET wind-down — no liable acquisitions
  spot_price_cy:
    unit: "$/certificate"
    escalation_rate_pct: 0.0
    by_cy:
      2025: 2.0
      2026: 2.0
      2027: 2.0
      2028: 2.0
      2029: 2.0
      2030: 2.0
      2031: 0.0

# ---------------------------------------------------------------------------
# STC — CY basis. Flat 11.67% STP and $40/cert through CY2030, zero from CY2031.
# SRES phaseout from CY2031.
# ---------------------------------------------------------------------------
stc:
  phaseout_year: 2031
  stp_pct_cy:
    unit: "%"
    escalation_rate_pct: 0.0
    by_cy:
      2025: 11.67
      2026: 11.67
      2027: 11.67
      2028: 11.67
      2029: 11.67
      2030: 11.67
      2031: 0.0
  spot_price_cy:
    unit: "$/certificate"
    escalation_rate_pct: 0.0
    by_cy:
      2025: 40.0
      2026: 40.0
      2027: 40.0
      2028: 40.0
      2029: 40.0
      2030: 40.0
      2031: 0.0

# ---------------------------------------------------------------------------
# RESERVE CAPACITY — Capacity year basis (1 Oct – 30 Sep). See §5.4.
# ---------------------------------------------------------------------------
ircr:
  mode: "actual_12_peak"                  # actual_12_peak | window_proxy
  aemo_csv_url: "https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv"
  cache_ttl_hours: 24

  # Source these from your AEMO settlement notice for each capacity year.
  # The placeholder value 1.0 triggers a TUI warning — REPLACE with actual values.
  tdl_ratio_cap:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_cap_year_end:
      2026: 1.0000   # PLACEHOLDER — REPLACE
      2027: 1.0000
      2028: 1.0000
  total_ratio_cap:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_cap_year_end:
      2026: 1.0000   # PLACEHOLDER — REPLACE
      2027: 1.0000
      2028: 1.0000
  rcp_dollars_per_mw_year_cap:
    unit: "$/MW/yr"
    escalation_rate_pct: 2.5            # escalation beyond last forecast year
    by_cap_year_end:
      2026: 160000.0                    # default; manually extend across time as needed
    # Years beyond 2026 are auto-escalated at 2.5%/yr until the user extends this list.

  # SRCC (Shared Reserve Capacity Cost) loading, applied as customer_mw × (1+srcc%).
  # Default decline path: 26% → 7% over 5 cap-years, then stabilises at 7%.
  srcc_pct_cap:
    unit: "%"
    escalation_rate_pct: 0.0
    by_cap_year_end:
      2026: 26.00
      2027: 21.25
      2028: 16.50
      2029: 11.75
      2030: 7.00
      2031: 7.00

  future_peaks_strategy: "repeat_latest"  # repeat_latest | user_supplied
  # Mode B fallback: time-of-day window is auto-derived from the AEMO CSV.
  # Override only if you want to constrain it further.
  # window_proxy_override_start_hour: null
  # window_proxy_override_end_hour: null

# ---------------------------------------------------------------------------
# AEMO ESS — FY basis, $/MWh
# ---------------------------------------------------------------------------
ess:
  rate_per_mwh_fy:
    unit: "$/MWh"
    escalation_rate_pct: 2.5
    by_fy_end:
      2026: 1.50
      2027: 1.55
      2028: 1.60

# ---------------------------------------------------------------------------
# AEMO MARKET FEES — FY basis, $/MWh
# ---------------------------------------------------------------------------
market_fees:
  rate_per_mwh_fy:
    unit: "$/MWh"
    escalation_rate_pct: 2.5
    by_fy_end:
      2026: 0.50
      2027: 0.52
      2028: 0.53

# ---------------------------------------------------------------------------
# 100% RENEWABLE PRODUCT — optional; FY basis
# ---------------------------------------------------------------------------
renewable_product:
  mode: "premium_all_imports"             # premium_all_imports | free_power_window
  premium_per_mwh_fy:
    unit: "$/MWh"
    escalation_rate_pct: 2.5
    by_fy_end:
      2026: 12.0
      2027: 12.5
      2028: 13.0
  free_windows: []                        # used only when mode == "free_power_window"

# ---------------------------------------------------------------------------
# LOSS FACTORS — FY basis
# ---------------------------------------------------------------------------
losses:
  apply_dlf_tlf_to_volumetric: true
  dlf_fy:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_fy_end:
      2026: 1.0500
      2027: 1.0500
      2028: 1.0500
  tlf_fy:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_fy_end:
      2026: 1.0000
      2027: 1.0000
      2028: 1.0000
```

### 5A.3 Loader (`cost_stack/yaml_loader.py`)

```python
def load_cost_stack(path: Path, project_start: pd.Timestamp, project_life_years: int) -> CostStackInputs:
    """Load and validate a cost-stack YAML.

    Validates:
    - schema_version is supported.
    - Every series has by_<key> with at least one entry, escalation_rate_pct, unit.
    - For every series, the project window can be resolved (no below-horizon lookups).
    - mode-dependent fields are present (e.g. tou_windows required when mode=tou_*).
    - Free windows have valid TOU shape when mode=free_power_window.

    Returns a fully-populated CostStackInputs.
    """
```

The TUI's "Cost stack" screen (§8.1 #5) does **not** allow per-cell editing of the YAML; instead it surfaces the path to the YAML, shows the resolved series in a table for each component (year-on-year), and reports any validation errors with line numbers. Users edit the YAML in their preferred editor and reload from the TUI. This keeps a single source of truth and avoids reproducing a complex grid editor in the terminal.

### 5A.4 Discount rate and base FY for finance

`FinanceConfig.base_fy_end` declares the FY in which all capex/opex inputs are denominated. The cost-stack YAML's `metadata.base_fy_end` must match. Cash flows in year *y* of the project are nominal AUD (because the cost-stack series are nominal-escalated themselves). The discount rate is therefore a **pre-tax nominal** rate (default 10.5%). Two important conventions to document prominently:

- **Nominal, not real**: mixing nominal cash flows with a real discount rate is the most common DCF error. All escalation in the YAML produces nominal cash flows; the discount rate must match.
- **Pre-tax, not post-tax**: the spec does not model tax effects (depreciation shield, GST, etc. — see §13 out-of-scope). The discount rate must therefore be pre-tax. Using a post-tax WACC against pre-tax cash flows over-discounts.

### 5A.5 Profile replay across project life

The user supplies a historical load profile (typically 12 months). This profile is **mapped onto each project year** while preserving day-of-week alignment (weekday-to-weekday, weekend-to-weekend, public-holiday-to-weekend-or-holiday).

**Full algorithm lives in §7.2** (`utils/calendar_map.py`), because it's tightly coupled to the optimiser's dispatch-replay flow. Key points for the cost stack:

- Year 1 of the project is mapped from the historical source; subsequent years are mapped from year 1.
- All FY/CY/Cap-year price resolutions use the **project-year** calendar dates (the stamped target dates), not the original source dates.
- A `calendar_map.csv` is generated alongside every run, recording for every project-year interval which source interval it was drawn from. This is the auditable artefact.
- Cap-year alignment: a project running 1 Jul → 30 Jun spans **two cap years per FY** (a cap year ends 30 Sep, so each FY = last 3 months of cap year N + first 9 months of cap year N+1). The IRCR cost component must be calculated per cap year, not per FY.

This mapping is **deterministic** (same inputs → same map) and **does not use any AI / external service**; see §7.2.4 for the reasoning.

### 5A.6 File layout
```
wem_solar_bess_optimiser/data/
├── price_lists/                    # network — §10A
│   ├── 2024-25/                    # one dir per FY ending year (4-digit-2-digit)
│   │   ├── unbundled-pricing-tables-2024-25.xlsx
│   │   ├── *.npy
│   │   ├── *.csv
│   │   ├── table_to_filename_mapping.json
│   │   ├── tariff_to_table_mapping.json
│   │   └── checksums.json
│   └── 2025-26/
│       └── ...
├── cost_stack_template.yaml        # template, with §5A.2 schema
└── examples/
    ├── cost_stack_optimistic.yaml
    ├── cost_stack_pessimistic.yaml
    └── cost_stack_high_renewable.yaml  # for sensitivity studies
```

Ship three example YAMLs so users have something to fork.

### 5A.7 Acceptance criteria
- Loading `cost_stack_template.yaml` succeeds and round-trips through the pydantic models.
- Querying any series at a year within the YAML returns the exact YAML value (no interpolation).
- Querying any series at a year beyond the last YAML key returns `last_value × (1 + esc)^n` to floating-point precision.
- A project starting in FY26 with 25-year life resolves the year-50 (FY51) rate without error for every series.
- Loading a YAML with a missing series (e.g. no `ess`) fails with a clear pydantic validation error pointing at the missing path.
- LGC and STC series correctly use CY keys; querying `cy_for(Timestamp("2025-12-31 23:30"))` returns 2025, and `cy_for(Timestamp("2026-01-01 00:00"))` returns 2026.
- Capacity year: `cap_year_end_for(Timestamp("2025-09-30 23:30"))` returns 2025; `cap_year_end_for(Timestamp("2025-10-01 00:00"))` returns 2026.
- FY: `fy_end_for(Timestamp("2025-06-30 23:30"))` returns 2025; `fy_end_for(Timestamp("2025-07-01 00:00"))` returns 2026.

---

## 5. The cost stack (`cost_stack/`)

This is the heart of the tool. **The principle:** for any 30-min load series `L[t]` (kWh imported from grid, post-solar, post-BESS), produce a `$[t]` series and the annual roll-up. Each component is additive.

### 5.1 Network (`cost_stack/network.py`)
- Wrap `wp_tariff_calculator.calculate_tariff_cost(df, standing_data, tariff, cmd, pf)`.
- The upstream returns **monthly** aggregated charges. Run it **per FY** using that FY's vendored price-list directory:
  1. Slice the project-life import DataFrame by FY (`fy_end_for(t)`).
  2. For each FY, swap the upstream loaders' path to `data/price_lists/<FY-prev>-<FY-2digit>/` (e.g. FY26 → `2025-26/`). The patch from §10A.3 must accept a per-call FY override (re-implement as a context manager: `with use_price_list_fy(2026): calculate_tariff_cost(...)`).
  3. Sum the FY-level results to get project-life network cost.
- If a vendored price list is missing for an FY in the project window, **escalate** the latest available FY's prices forward at a single configurable rate (default 2.5%/yr) — this is the *only* automatic escalation for network (since WP price lists are not forecast beyond the current AA period). Warn loudly when this fallback is used and tag the affected FYs in the export.
- Provide `network_annual_cost(import_df_for_fy, standing_data, tariff, fy_end) -> (total_aud, breakdown_df)`.
- **Tariff selection during optimisation**: by default hold the tariff fixed at `standing_data["current_tariff"]`. Add an `--reselect-tariff` flag that calls `find_lowest_cost_tariff(import_df, standing_data)` per FY and uses the cheapest eligible tariff *for that FY*. Document the runtime cost (≈20× slower) in the TUI.

### 5.2 Energy (`cost_stack/energy.py`)

#### 5.2.1 Modes
Two supported modes (plus a degenerate `flat` case):
- **`tou_peak_offpeak`** — 2 windows: a peak window and an "off-peak" catch-all covering all other times. Each window has its own FY rate series with its own escalation.
- **`tou_custom`** — 3 or more windows (e.g. peak + shoulder + off-peak). Each window has its own FY rate series with its own escalation.
- **`flat`** — single rate series, no time-of-day differentiation. Rarely used in practice; supported for completeness.

**`spot_pass_through` is not supported.** Wholesale spot price forecasts are not reliable beyond 1–2 years and we don't ask the user to provide them. All energy pricing is TOU-with-escalation supplied through the YAML.

#### 5.2.2 Implementation
For each 30-min interval at timestamp `t`:
1. Determine `fy = fy_end_for(t)`.
2. By mode:
   - `flat`: `rate = energy.flat_rate_fy.resolve(fy)`.
   - `tou_peak_offpeak` / `tou_custom`: identify the matching `TOUWindowSeries` using day-of-week + hour-of-day classifier (reuse the upstream `wp_tariff_calculator.quantity_calcs.calculate_consumption_categories` logic for consistency); then `rate = window.rate_fy.resolve(fy)`. If no window matches, raise (user must supply a catch-all window like the "off-peak" example in §5A.2).
3. `$ = (kWh × rate_per_mwh) / 1000`.

Vectorise: do the FY resolution **once per FY** for the whole interval index, then broadcast.

### 5.2A Export pricing / feed-in revenue (`cost_stack/export_pricing.py`)

For each 30-min interval at timestamp `t` with grid export `e_kwh` (kWh exported to the grid post-system):
1. `fy = fy_end_for(t)`.
2. `rate = export_pricing.feed_in_per_mwh_fy.resolve(fy)`.
3. `revenue_$ = e_kwh × rate / 1000`.
4. Revenue is **subtracted** from the cost stack total (it offsets import costs in the savings calculation).

Default: `feed_in_per_mwh_fy = 0` for every FY. This is a conservative assumption — most C&I customers in WA do not have a feed-in arrangement, or have one that pays so little it doesn't move sizing decisions. The user can override with their negotiated rate (typically a single $/MWh or a TOU schedule encoded as a flat FY series).

**Losses on exports**: feed-in revenue is **not** uplifted by DLF × TLF — the revenue is paid at the meter, not at the network reference node. Do not apply losses to export revenue.

**Treatment in the LP objective**: export revenue contributes `−export_price × x[t]` to the minimisation objective (§6.4). With the default $0, the LP has no incentive to push exports beyond serving load and BESS — which is the right behaviour for a "no feed-in" customer.

### 5.3 LGC & STC (`cost_stack/lgc.py`, `cost_stack/stc.py`)
For each 30-min interval at timestamp `t`:
1. `cy = cy_for(t)`.
2. LGC: `$ = kWh × (lgc.rpp_pct_cy.resolve(cy) / 100) × lgc.spot_price_cy.resolve(cy) / 1000`.
3. STC: if `cy >= stc.phaseout_year`, $ = 0. Otherwise: `$ = kWh × (stc.stp_pct_cy.resolve(cy) / 100) × stc.spot_price_cy.resolve(cy) / 1000`.
4. Liability is on **gross grid imports** (post-solar-post-BESS imports only — exports and on-site solar consumption are not liable acquisitions).

Vectorise per CY (typically 1–2 CY transitions per FY of data).

### 5.4 IRCR (`cost_stack/ircr.py`) — Reserve Capacity, the careful one

The IRCR (Individual Reserve Capacity Requirement) charge is the customer's allocated share of WEM Reserve Capacity costs. It is calculated from the customer's demand at the **12 Peak SWIS Trading Intervals** within the most recent **Hot Season** (1 Dec – 1 Apr), then scaled by two AEMO loss/coverage ratios (TDL_Ratio and Total_Ratio) and the Reserve Capacity Price ($/MW/yr).

This is the methodology used by AEMO for the post-October-2023 WEM. The 12 Peak SWIS Trading Intervals are published by AEMO at:
**`https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv`**

#### 5.4.1 Calculation steps

For each capacity year *c* (ending 30 Sep) falling within the project window:

1. **Resolve the RCP** for capacity year *c*: `rcp = ircr.rcp_dollars_per_mw_year_cap.resolve(c)`.
2. **Resolve the ratios** for capacity year *c*:
   - `tdl = ircr.tdl_ratio_cap.resolve(c)`
   - `total = ircr.total_ratio_cap.resolve(c)`
   - `srcc_pct = ircr.srcc_pct_cap.resolve(c)` — Shared Reserve Capacity Cost loading (%)

   TDL and Total are static AEMO settlement inputs supplied by the user. SRCC is a separate cost-recovery uplift declining over the first few capacity years post-reform; ships with a default decline path (see §5.4.6).
3. **Identify the 12 Peak Intervals** for capacity year *c* using the chosen mode (see §5.4.2 and §5.4.3 below). The 12 intervals must fall within capacity year *c*'s Hot Season (1 Dec of cap-year-end−1 to 1 Apr of cap-year-end, the dates published by AEMO).
4. **Extract customer demand** at each of those 12 intervals from the **net import** load profile (post-solar-post-BESS). For each 30-min interval, MW = kWh × 2 / 1000.
5. **Take the median** of the 12 customer MW values. This is the customer's coincident peak (MW).
6. **Apply the ratios and SRCC loading**:

   ```
   customer_capacity_mw = median × tdl × total × (1 + srcc_pct / 100)
   ```

7. **Annual cap-year IRCR cost** = `customer_capacity_mw × rcp`.
8. **Allocate the annual cost back to the 12 contributing intervals only** for a per-interval $ series (each interval gets `annual_cost / 12`). This is the right thing for BESS dispatch incentives — it tells the optimiser exactly which intervals are worth shaving — even though commercially the charge is billed as a lump.

The 12 peak intervals are identified **per Hot Season per capacity year**, not per FY or CY. A project spanning 1 Jul 2025 → 30 Jun 2050 covers cap-years ending 2026..2050 — each with its own Hot Season, its own 12 peaks, its own RCP, SRCC%, and its own annualised cost.

The full formula in one line:
```
IRCR_$/yr = median_12_peak_MW × TDL × Total × (1 + SRCC%) × RCP_$/MW/yr
```

#### 5.4.2 Mode A: `actual_12_peak` (default)

Use the 12 Peak SWIS Trading Intervals as published by AEMO.

1. **Fetch the AEMO CSV** at app startup (cache to `~/.cache/wem-optimiser/peak-intervals-<extracted_at>.csv`). The TUI offers a manual "refresh" action; otherwise refresh on first run of each session if the cached file is >24 hours old.
2. **Parse the CSV** with columns `Peak Type, Trading Interval, Period Start, Period End, Extracted At`. Filter rows where `Peak Type == "12 Peak SWIS Trading Intervals"` (ignore legacy `"4 Peak SWIS Trading Intervals"` rows — these are pre-2023 and structurally different).
3. **Identify the relevant Hot Season** for capacity year *c*:
   - For the **current** capacity year (the one published by AEMO most recently): use the rows with the latest `Period End`. For example, in 2026, AEMO will publish 12 intervals with `Period Start = 2025-12-01 08:00:00` and `Period End = 2026-04-01 08:00:00` — these are the peaks used for capacity year ending 2026.
   - For **historical** capacity years (back-testing on past load profiles): match on `Period Start` year — e.g. capacity year ending 2025 uses rows where `Period Start = 2024-12-01 08:00:00`.
   - For **future** capacity years (project life beyond the last published Hot Season): default to using the most recent published Hot Season's intervals as a proxy, and document the assumption in the export. The user can also supply a list of presumed peak intervals via the YAML (e.g. for stress-testing).
4. **Timestamp convention**: AEMO's `Trading Interval` is **period-ending**. The user's load profile uses **period-starting** timestamps (e.g. the `Interval_Start` column in the upstream sample). To align: when looking up customer demand at the AEMO interval `2026-02-02 18:30:00`, fetch the load row at `2026-02-02 18:00:00`. **This must be a comment in the code and an assertion** — getting this wrong silently halves or doubles every IRCR number.
5. **Handle missing customer data**: if the load profile doesn't cover all 12 AEMO peak interval dates (e.g. the load profile is from 2022, but the AEMO peaks are from Dec 2025–Mar 2026), then this mode **cannot** be used as-is. The TUI surfaces this and offers Mode B as a fallback. Importantly, **after calendar-mapping the load profile to project year 1 (§7.2)**, the project-year dates may align with the AEMO peak dates — try the lookup against the calendar-mapped (re-stamped) load first, then fall back to Mode B if any of the 12 intervals are still missing.

#### 5.4.3 Mode B: `window_proxy` (fallback)

Used when the load profile doesn't cover the exact AEMO peak interval dates. The approach: keep the same statistical method (median × ratios × RCP) but find the **top 12 intervals in the customer's own data** that fall within the time-of-day bounds revealed by the AEMO publication.

1. **Derive the time-of-day window** from the AEMO 12 Peak Intervals for the most recent Hot Season:
   - `window_start_hour = min(t.time() for t in aemo_peaks)` — typically 17:00 (the start of the 17:00–17:30 interval).
   - `window_end_hour = max(t.time() for t in aemo_peaks) + 30 minutes` — typically 19:00 (the end of the 18:30–19:00 interval).
   - The window may span 2 hours, 1.5 hours, or even 30 minutes — derive it from the actual published data, don't hardcode.
2. **Filter customer load** to:
   - **Date range**: 1 December to 1 April (the Hot Season boundaries).
   - **Day type**: weekdays only (Mon–Fri). Public holidays are **not** excluded — consistent with the calendar-map decision (§7.2.1), public holidays are treated as their underlying weekday. The bias from a public holiday accidentally appearing in the top 12 is minor and conservative (such a day typically has reduced industrial load, so it would only enter the top 12 if peak-coincident demand truly was high).
   - **Time of day**: within `[window_start_hour, window_end_hour)`.
3. **Take the top 12 intervals** by customer demand (kWh).
4. **Same arithmetic as Mode A**: median MW × TDL_Ratio × Total_Ratio × RCP.
5. **Same per-interval allocation as Mode A**.

#### 5.4.4 Transparency requirements

The IRCR module **must** surface the methodology details in every output (TUI, CSV, HTML, PDF):
- Which mode was used (`actual_12_peak` or `window_proxy`).
- The 12 specific timestamps used (project-calendar stamped, with AEMO source timestamps in a second column).
- For Mode B: the derived time-of-day window (e.g. "17:00–19:00") and the source AEMO intervals it was derived from.
- The Hot Season window applied (e.g. "1 Dec 2025 – 1 Apr 2026").
- The values used: customer demand at each of the 12 intervals (kWh and MW), median MW, TDL_Ratio, Total_Ratio, SRCC%, RCP, final annual $.
- The `Extracted At` timestamp from the AEMO CSV (so the report records exactly which AEMO publication was used).

These are non-negotiable. IRCR is the single largest variable cost component for many C&I customers; if the user can't see how it was calculated, the tool is not fit for purpose.

#### 5.4.5 IRCRConfig (replaces the version in §2)

```python
class IRCRConfig(BaseModel):
    mode: Literal["actual_12_peak", "window_proxy"] = "actual_12_peak"
    aemo_csv_url: str = "https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv"
    aemo_csv_local_override: Optional[str] = None  # for offline/air-gapped use
    cache_ttl_hours: int = 24

    # Per-cap-year scalars supplied by the user from their AEMO settlement notice.
    # TDL and Total default to 1.0 as a fail-loud sentinel (user MUST set these).
    tdl_ratio_cap: CapYearRateSeries          # dimensionless
    total_ratio_cap: CapYearRateSeries        # dimensionless
    rcp_dollars_per_mw_year_cap: CapYearRateSeries

    # SRCC (Shared Reserve Capacity Cost) loading. Applied as a multiplier:
    # customer_capacity_mw = median × tdl × total × (1 + srcc_pct/100)
    # Ships with a default declining-to-7% path; see §5.4.6.
    srcc_pct_cap: CapYearRateSeries           # unit: "%"

    # Mode B only — knobs are auto-derived from the AEMO CSV by default, but can
    # be overridden if the user wants to constrain the window further.
    window_proxy_override_start_hour: Optional[str] = None   # "17:00" — derived from AEMO if None
    window_proxy_override_end_hour: Optional[str] = None     # "19:00"
    window_proxy_top_n: int = 12              # match the AEMO 12-peak convention

    # Future-year handling
    future_peaks_strategy: Literal["repeat_latest", "user_supplied"] = "repeat_latest"
    user_supplied_future_peaks: Optional[dict[int, list[str]]] = None
        # {2027: ["2027-02-01 18:30:00", ...]} — only used when strategy="user_supplied"
```

#### 5.4.6 YAML template entries

Add to the IRCR section of `cost_stack_template.yaml`:

```yaml
ircr:
  mode: "actual_12_peak"
  aemo_csv_url: "https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv"
  cache_ttl_hours: 24

  # Source these from your AEMO settlement notice for each capacity year.
  # If unsure, contact AEMO or your retailer.
  tdl_ratio_cap:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_cap_year_end:
      2026: 1.0000   # placeholder — REPLACE WITH ACTUAL VALUE
      2027: 1.0000
      2028: 1.0000
  total_ratio_cap:
    unit: "dimensionless"
    escalation_rate_pct: 0.0
    by_cap_year_end:
      2026: 1.0000   # placeholder — REPLACE WITH ACTUAL VALUE
      2027: 1.0000
      2028: 1.0000
  rcp_dollars_per_mw_year_cap:
    unit: "$/MW/yr"
    escalation_rate_pct: 2.5            # escalation beyond last forecast year
    by_cap_year_end:
      2026: 160000.0                    # default; manually extend across time as needed
    # Years beyond 2026 are auto-escalated at 2.5%/yr until the user extends this list.

  # Shared Reserve Capacity Cost loading. Declines linearly from 26% to 7%
  # over the first 5 capacity years post-reform, then holds at 7%.
  srcc_pct_cap:
    unit: "%"
    escalation_rate_pct: 0.0    # held flat once stabilised
    by_cap_year_end:
      2026: 26.00
      2027: 21.25
      2028: 16.50
      2029: 11.75
      2030: 7.00
      2031: 7.00     # stable from here forward; escalation_rate_pct=0 holds it

  future_peaks_strategy: "repeat_latest"
  # window_proxy_override_start_hour: null    # auto-derive from AEMO CSV
  # window_proxy_override_end_hour: null
```

#### 5.4.7 Acceptance criteria

- Fetching the AEMO CSV at `https://data.wa.aemo.com.au/datafiles/peak-intervals/peak-intervals.csv` succeeds and returns ≥12 rows of `"12 Peak SWIS Trading Intervals"`.
- Mode A produces an annual IRCR cost equal to `median(12 customer MW values) × TDL_Ratio × Total_Ratio × (1 + SRCC%) × RCP` for a fixture load profile, matching a hand-calculated value to within $0.01.
- Period-starting vs period-ending timestamp alignment: a test fixture with a known load profile and the AEMO `2026-02-02 18:30:00` interval correctly looks up the customer's `2026-02-02 18:00:00` row (interval starting). Asserting the wrong direction must fail the test.
- Mode B derives the time-of-day window correctly: given the 12 AEMO peaks all at 17:00–19:00, the window is `("17:00", "19:00")`. Given peaks at 17:30–18:30, the window is `("17:30", "18:30")`.
- Mode B correctly excludes weekends from the candidate pool. Public holidays are not special-cased (a public holiday on a weekday remains eligible — consistent with §7.2.1).
- The TUI and every export show all 12 chosen timestamps, the median MW, both ratios, the SRCC%, the RCP, the final $, the mode used, and (for Mode A) the AEMO `Extracted At` timestamp.
- TDL_Ratio or Total_Ratio set to 1.0 (the placeholder default) triggers a TUI warning: "*TDL_Ratio = 1.0 looks like the placeholder — confirm from your AEMO settlement notice.*"
- SRCC% follows the default decline path 26% → 7% over 5 cap-years (CapYE 2026 → 2030) and holds at 7% thereafter; deviations in the YAML are reported in the export's methodology section.
- Setting `srcc_pct_cap` to 0% for all cap-years (a sensitivity case) reduces the IRCR result by exactly `srcc/(1+srcc)` of the base value — assert this on a 26% case.
- If the load profile is calendar-mapped (§7.2) to a project year that aligns with a Hot Season AEMO publishes, Mode A succeeds; if the project year is beyond the last published Hot Season, `future_peaks_strategy="repeat_latest"` re-uses the most recent published intervals (shifted to project-year dates) and the export tags the affected years.

### 5.5 ESS (`cost_stack/ess.py`) and Market Fees (`cost_stack/market_fees.py`)
For each interval at `t`: `fy = fy_end_for(t)`, then `$ = kWh × series.resolve(fy) / 1000`. Both are FY-keyed adders on imports.

### 5.6 Renewable product (`cost_stack/renewable_product.py`)
- `premium_all_imports`: for each interval, `fy = fy_end_for(t)`, `$ = kWh × premium_per_mwh_fy.resolve(fy) / 1000`.
- `free_power_window`: for any interval matching a `free_windows` entry, **zero out the energy component** for that interval (only — not network, not LGC/STC, those still apply because the retailer absorbs them in this product type; document the assumption and make it toggleable).

### 5.7 DLF and TLF (`cost_stack/losses.py`)
For each interval at `t`: `fy = fy_end_for(t)`, `dlf = losses.dlf_fy.resolve(fy)`, `tlf = losses.tlf_fy.resolve(fy)`.
- Apply `dlf × tlf` as a **multiplier** to volumetric components: energy, LGC, STC, ESS, market fees, renewable-product premium.
- Do **not** apply to network charges (those are at the connection point already, and DLF/TLF reside upstream of the meter in regulatory terms).
- Do **not** apply to IRCR (capacity-based, allocated to demand at coincident peak — no loss uplift in WEM settlement).
- Provide a single function `apply_losses(volumetric_series, t_index, losses_cfg) -> series`.

### 5.8 Stack orchestrator (`cost_stack/stack.py`)
```python
def compute_cost_stack(
    import_kwh_30min: pd.Series,       # net grid import per interval, post-solar-post-BESS
    standing_data: SiteStandingData,
    cost_inputs: CostStackInputs,
    tariff: str,
) -> CostStackResult:
    """Returns annual totals + per-component 30-min series for charting.
    Resolves FY/CY/Cap-year rates per interval and aggregates to project-life totals."""
```
`CostStackResult` = dataclass with: total $, per-component $, per-component 30-min Series, monthly breakdown, **per-FY breakdown**, per-CY breakdown (LGC/STC), per-Cap-year breakdown (IRCR).

### 5.9 Acceptance criteria
- For a flat 10 kWh-per-interval load all year on RT5 in Perth (no solar, no BESS), using a constant-rate YAML (all series flat across years), the total cost stack reproduces a hand-calculated comparison spreadsheet (provide one as `tests/fixtures/baseline_flat_load.xlsx`) within 1%.
- Setting all CostStackInputs fields except network to zero reproduces exactly the upstream `calculate_tariff_cost` result.
- Toggling DLF from 1.0 to 1.05 (for one FY only) increases volumetric components by exactly 5% **in that FY only** and leaves network and IRCR unchanged.
- Running the same load profile under two YAMLs that differ only in `lgc.spot_price_cy[2026]` (e.g. $30 vs $60) doubles only the LGC component for CY2026 intervals and leaves all other components unchanged.
- A 25-year run where every series escalates at 2.5% reproduces, in each year, the prior year × 1.025 to floating-point precision for all components beyond the YAML's last forecast year.

---

## 6. BESS dispatch

### 6.1 State model (`bess/model.py`)
Continuous SoC in kWh, bounded by `[soc_min × energy_kwh, soc_max × energy_kwh]`. Power limited to `±power_kw × interval_hours` kWh per step.

**RTE accounting** — use one-way efficiency `η = √RTE`:
- Charging: `SoC[t+1] = SoC[t] + η × charge_kwh_ac`
- Discharging: `SoC[t+1] = SoC[t] − (1/η) × discharge_kwh_ac`

…where `charge_kwh_ac` and `discharge_kwh_ac` are AC-side (grid-facing) energies. This gives the correct round-trip behaviour for both AC and DC coupling. For **DC coupling**, the same η is applied but the source/sink is the solar DC bus, which means solar→BESS bypasses one inverter conversion (model this as `η_dc_coupling = η × inverter_eff` for the solar-to-battery path only).

### 6.2 AC vs DC coupling — what changes
- **AC-coupled:** solar AC and BESS AC sum at the meter. Clipping happens at the solar inverter. BESS can charge from grid (if `allow_grid_charge`) or solar AC.
- **DC-coupled:** solar DC charges BESS *before* the shared inverter. The shared inverter clips total DC dispatch to `inverter_kw`. Benefit: recover otherwise-clipped solar energy. Cost: BESS can't be charged from grid without going through the inverter twice (model this as an `allow_grid_charge` flag that, if true, uses `η_grid_charge = η / inverter_eff` — extra penalty).

Make this a single function `apply_coupling_topology(solar_ac, bess_dispatch, config) -> grid_import` that handles both cases. Add unit tests for each.

### 6.3 Rule-based dispatch (`bess/dispatch_rule.py`)
Priorities, in order:
1. **Self-consume solar surplus**: if `solar > load`, charge BESS with the surplus (up to power and SoC limits).
2. **Discharge to cover load** during expensive intervals (where "expensive" = top quartile of marginal $/kWh across the year — pre-compute the threshold from `cost_stack`).
3. **Peak shave for IRCR**: forecast SWIS peak windows (use the `IRCRConfig` synthetic windows even when `actual_12_peak` mode is selected — perfect foresight of which 12 intervals are peaks is unrealistic for a rule-based strategy; this is intentional).
4. **Avoid charging from grid** unless `allow_grid_charge` is true; even then, only during cheapest quartile.
5. **Export** surplus (after BESS full + load met) if `export_allowed`, capped at `export_cap_kw`.

The strategy is greedy-by-interval with a 24-hour look-ahead for peak-shave decisions. Document each rule's parameter as a tunable.

### 6.4 LP dispatch (`bess/dispatch_lp.py`)
Perfect-foresight linear program using `linopy`. Decision variables per interval *t*:
- `c[t]` ≥ 0 — charge AC kWh
- `d[t]` ≥ 0 — discharge AC kWh
- `g[t]` ≥ 0 — grid import kWh
- `x[t]` ≥ 0 — export kWh
- `s[t]` — SoC kWh

Constraints:
- Energy balance: `load[t] + c[t] + x[t] = solar_ac[t] + d[t] + g[t]`
  *(For DC coupling: replace `solar_ac[t]` with the post-coupling effective AC equivalent — pre-process `solar_ac` and `c[t]` accordingly. See §6.2.)*
- SoC dynamics: `s[t] = s[t-1] + η·c[t] − (1/η)·d[t]`, `s[0] = initial_soc × energy_kwh`
- SoC bounds: `soc_min·energy_kwh ≤ s[t] ≤ soc_max·energy_kwh`
- Power bounds: `c[t] ≤ power_kw × interval_hours`, same for `d[t]`
- Export cap: `x[t] ≤ export_cap_kw × interval_hours` (and `x[t] = 0` if `not export_allowed`)
- No grid charging (optional): `c[t] ≤ solar_ac[t]` if `not allow_grid_charge`

Objective:
- Minimise `Σ_t (price[t] × g[t] − export_price[t] × x[t])` where `price[t]` is the **marginal $/kWh of the cost stack** at *t*. This is the trick — IRCR contributes `RCP × IRCR_kW_per_kWh_at_peak` to `price[t]` *only at peak intervals*, so the LP correctly shaves them.

**Caveat:** the marginal-cost approximation works perfectly for volumetric components and for IRCR (since each peak interval has a fixed marginal value once we know the 12 peaks). It does **not** capture network demand charges (kVA-based monthly maxes), which are non-linear. **Workaround:** add a Big-M variable for the max kVA per month and bind it linearly: `max_kVA_month_m ≥ g[t] / interval_hours / pf` for all *t* in month *m*. Add `network_demand_rate_per_kVA × max_kVA_month_m` to the objective. This makes the LP a (still-linear) program with monthly peak-shaving baked in — *the most important change vs. naive dispatch*.

Solve options:
- Use `linopy` with the HiGHS solver (free, fast). For a year of 30-min data (17,520 intervals) plus 12 monthly peak vars, this solves in a few seconds.
- For project-life evaluation, solve **year by year** (load + solar profile changes due to degradation) and stitch — far faster than a 25-year monolithic LP and the initial SoC of year *y*+1 = final SoC of year *y* is a negligible coupling.

### 6.5 Comparison
After both strategies run for the same configuration, report:
- $ savings (LP − Rule), expected to be ≥ 0.
- Where the LP wins (peak-shave events captured, deeper arbitrage, etc.).
- Use **rule-based as the realistic baseline** for the final NPV and the **LP as an upper bound**. Flag any configuration where the LP-vs-Rule gap is >15% of savings — that means dispatch quality matters disproportionately and the user should consider real-time control investment.

### 6.6 Acceptance criteria
- For zero BESS: both dispatchers return identical results (just solar self-consumption + export).
- For a 1-day toy problem (24 intervals, known optimum), LP returns the optimum to within solver tolerance.
- RTE is conserved over a full charge→full discharge cycle: `discharge_kwh_total ≈ charge_kwh_total × RTE` within 0.5%.

---

## 7. Optimiser (`optimiser/`)

### 7.1 Architecture: year-1 dispatch, every-config finance

The optimiser does **one dispatch solve per configuration**, on year 1 only — but computes **full project-life NPV/IRR/payback for every configuration in the sweep**, not a subset. This is the right shape because:

- BESS dispatch on year-1 prices is the expensive operation (especially LP). Re-solving it every year contributes little because the load shape (post-replay) is the same and the price *ranking* across intervals is roughly preserved year-on-year (peak is still peak, off-peak is still off-peak).
- Once the year-1 dispatch *pattern* is known (charge in interval *t*, discharge in interval *t'*, etc.), applying it to each subsequent year's prices and degraded equipment is cheap arithmetic — no optimisation needed.
- The user gets a financial result for **every** cell of the (solar × BESS) heatmap, not just a top-N. This is what makes the heatmap defensible: every cell shows its true project NPV, not a year-1 proxy.

The flow per configuration:

```
1. Map the historical load profile to project-year-1 calendar    (§7.2 — preserves weekday/weekend)
2. Build year-1 solar generation profile aligned to that calendar
3. Solve BESS dispatch for year 1 only                           (rule or LP)
4. Compute year-1 cost stack and savings                         (true baseline vs with-system)
5. For each subsequent project year y in 1..project_life-1:
   5a. Re-stamp the year-1 dispatch pattern onto year-y calendar (same weekday-preserving map)
   5b. Apply solar degradation (year-y factor) and BESS capacity fade
   5c. Recompute grid import / export with degraded outputs
   5d. Compute year-y cost stack using year-y prices (FY/CY/Cap-year resolved)
   5e. Compute year-y savings = year-y baseline − year-y with-system
6. NPV / IRR / payback over the full savings stream
```

### 7.2 Calendar mapping for historical load data (`utils/calendar_map.py`)

This is the most subtle correctness issue in the whole tool. **Historical load data must be re-stamped onto project-year calendars while preserving weekday-vs-weekend alignment.** A naive "shift all timestamps by N years" breaks this because the day-of-week drifts (1 Jan 2023 was a Sunday; 1 Jan 2026 is a Thursday).

#### 7.2.1 The mapping problem

Given:
- Source load profile spanning some historical period (e.g. 1 Apr 2023 → 31 Mar 2024).
- Target project year (e.g. 1 Jul 2025 → 30 Jun 2026).

We need a function `target_date → source_date` such that:
1. Day-of-week matches: target Monday → source Monday, target Saturday → source Saturday, target Sunday → source Sunday.
2. Seasonality is preserved as closely as possible: target Jan day → source Jan day (or as near as the day-of-week constraint allows; differ by at most ~6 days).
3. The mapping is deterministic, reproducible, and inspectable.

**Public holidays are intentionally not handled.** A target public holiday is treated as its underlying weekday (e.g. ANZAC Day on a Tuesday → maps to a Tuesday in source). Rationale: public-holiday load patterns vary widely by customer type (some are closed, some are at normal weekend levels, some are at full weekday levels); a calendar-based assumption would be wrong roughly half the time. We keep the calendar map simple and predictable, and let the small distortion wash through. This also removes the `holidays` library as a dependency.

#### 7.2.2 Algorithm (deterministic, code-only)

Use the **"matching day type, nearest calendar position"** algorithm with only three day types: weekday / saturday / sunday.

```python
def build_calendar_map(
    source_index: pd.DatetimeIndex,
    target_start: pd.Timestamp,
    target_end: pd.Timestamp,
) -> pd.DataFrame:
    """
    Returns a DataFrame indexed by every target 30-min interval, with columns:
    - 'source_timestamp'  : the source interval to copy values from
    - 'target_day_type'   : 'weekday' | 'saturday' | 'sunday'
    - 'source_day_type'   : same classification on the source side
    - 'day_offset_days'   : abs(target_day_of_year - source_day_of_year)
    - 'is_exact_match'    : True iff day_type matches and day_offset ≤ 7

    Algorithm:
    1. Classify every source DATE and every target DATE as weekday / saturday / sunday.
    2. For each target date d_t:
       a. Compute its day_type. List candidate source dates of the same day_type.
       b. Pick the candidate with the smallest |day_of_year(d_t) - day_of_year(d_s)|,
          using a circular metric (so 31 Dec and 1 Jan are close).
       c. Copy that source date's 48 intervals (30-min) to d_t.
    3. Repeat for every target date.

    Day type classification: weekday (Mon–Fri), saturday, sunday. Public holidays
    are NOT special-cased; they inherit their underlying weekday classification.
    """
```

Properties:
- **Deterministic**: same inputs → same map, every run. No dependence on external calendar data.
- **Inspectable**: the map is a DataFrame; export it to CSV with the run, so any auditor can see exactly which source date fed each target date.
- **Reuses source data**: most source dates get used 1× per project year; some get used 0× or 2× depending on calendar alignment. Distribute usage as evenly as possible by, on ties, preferring the least-recently-used source date.

#### 7.2.3 When the source data isn't 12 months

If the source data spans **multiple full years**: use the most recent complete year by default. Offer a "use weighted average year" pre-process toggle that averages corresponding day-types across source years before mapping — useful for noisy data, off by default.

If the source data is **less than 12 months**: this is a hard problem. Don't tile; instead, **raise** with a clear error message asking for at least 12 months. Offer in the TUI a "synthesize missing months from same-day-type averages of available months" toggle — opt-in, flagged as low confidence in all exports.

If the source data is **exactly 12 months but doesn't span a clean FY**: shift the source year reference so its first month aligns to the project year's first month, then map day-by-day.

#### 7.2.4 Why deterministic code rather than AI

Three reasons not to use an LLM/model for this step:

1. **Reproducibility**. The tool produces capital-investment recommendations. The same input must always give the same output. An LLM call breaks this without elaborate seeding and version pinning, and even then is fragile across model updates.
2. **Auditability**. A regulator or finance committee asking "why was 14 Feb 2026 (Saturday) mapped to 11 Feb 2024 (Sunday)?" deserves an answer in 2 lines of code logic, not "the model decided."
3. **It's not a hard problem**. The matching-day-type / nearest-date algorithm has a clear correct answer. AI shines at fuzzy semantic problems; this is a deterministic calendar problem.

#### 7.2.5 Acceptance criteria

- Every target weekday maps to a source weekday; every target Saturday to a source Saturday; every target Sunday to a source Sunday.
- Map is deterministic: rebuilding with the same inputs produces an identical DataFrame.
- `day_offset_days` median ≤ 4 and 95th percentile ≤ 10 across a one-year target window with a one-year source window.
- A target public holiday on a Monday (e.g. WA Foundation Day) maps to a source Monday — not a Saturday. This is intentional; document in the methodology section of every export.
- The calendar-map CSV is included in every export bundle.

### 7.3 Year-1 evaluation (`optimiser/year1.py`)

```python
def evaluate_year1(
    solar: SolarConfig,
    bess: BESSConfig,
    year1_load_df: pd.DataFrame,         # exactly 12 months at 30-min, project-year-1-stamped
    year1_solar_profile: pd.Series,      # kWh-per-kW aligned to the same index
    site: SiteStandingData,
    cost_inputs: CostStackInputs,
    tariff: str,
    dispatch: Literal["rule", "lp"],
) -> Year1Result:
    """Computes year-1 dispatch and year-1 cost stack.

    Returns the full Year1Result including the dispatch pattern itself
    (charge/discharge/SoC per interval) so it can be replayed in §7.5."""

@dataclass
class Year1Result:
    config_id: str
    solar: SolarConfig
    bess: BESSConfig
    # ---- cost stack year 1 ----
    baseline_cost_year1: float
    with_system_cost_year1: float
    savings_year1: float
    network_cost_year1: float
    energy_cost_year1: float
    lgc_cost_year1: float
    stc_cost_year1: float
    ircr_cost_year1: float
    ess_cost_year1: float
    market_fees_cost_year1: float
    renewable_product_cost_year1: float
    losses_uplift_year1: float
    # ---- dispatch pattern (the key new addition) ----
    bess_charge_kwh: pd.Series           # 30-min, year-1 stamped
    bess_discharge_kwh: pd.Series        # 30-min
    bess_soc_kwh: pd.Series              # 30-min
    solar_ac_kwh: pd.Series              # post-clipping AC delivery (pre-degradation)
    grid_import_kwh: pd.Series           # post-system
    grid_export_kwh: pd.Series           # post-system
    # ---- year-1 summary ----
    renewable_penetration_year1: float
    annual_solar_generation_kwh: float
    annual_solar_self_consumption_kwh: float
    annual_solar_export_kwh: float
    annual_bess_throughput_kwh: float
    bess_cycles_year1: float
    monthly_peak_kva_with_system: dict[int, float]
    dispatch_strategy: str
    runtime_seconds: float
```

The dispatch pattern series are **the central new artefact**: they let §7.5 replay subsequent project years without re-solving.

#### Year-1 window definition
The 12-month period starting at `project_start` (default 1 July of `base_fy_end - 1`). All FY/CY/Cap-year resolutions use the actual calendar dates within this window.

#### IRCR year-1 alignment

The Hot Season (1 Dec – 1 Apr) defining the 12 Peak SWIS Intervals always falls **within** a single project year (regardless of whether year 1 is anchored to FY or to cap-year), because the Hot Season is only 4 months long. A year-1 window starting 1 Jul 2025 fully contains the Hot Season 1 Dec 2025 – 1 Apr 2026. The IRCR cost is therefore assigned to capacity year ending 2026 (the cap-year that closes 30 Sep 2026, which the Hot Season belongs to under the AEMO procedure).

For project life replay (§7.5), each subsequent project year contains exactly one Hot Season and produces one cap-year IRCR cost — no fractional allocation needed.

### 7.4 Scenario sweep (`optimiser/sweep.py`)

The sweep is the **default and headline** sizing strategy. The user specifies ranges and steps for solar and BESS:

```python
class SweepConfig(BaseModel):
    solar_kw_range: tuple[float, float, float]    # (min, max, step), e.g. (0, 1000, 50)
    bess_kwh_range: tuple[float, float, float]    # (0, 2000, 100)
    bess_power_strategy: Literal["fixed_c_rate", "fixed_kw", "sweep"] = "fixed_c_rate"
    bess_c_rate: float = 0.5                       # power_kw = energy_kwh × c_rate
    bess_kw_range: Optional[tuple[float, float, float]] = None   # only when strategy="sweep"
    dc_ac_ratio: float = 1.3                       # fixed during sweep
    dispatch: Literal["rule", "lp"] = "rule"       # rule is the fast path
```

The sweep:
1. Generates the Cartesian product (e.g. 21 × 21 = 441 configs with C-rate strategy).
2. For each config: run `evaluate_year1` (§7.3), then `compute_project_life_finance` (§7.5) using the year-1 dispatch pattern.
3. Returns a `SweepResult` with full project NPV/IRR/payback for every cell.

```python
@dataclass
class SweepResult:
    configs: list[ConfigFullResult]                 # year-1 + project-life for each
    grid_solar_kw: list[float]
    grid_bess_kwh: list[float]
    metric_grids: dict[str, np.ndarray]
        # keys include: npv, irr, payback_years, renewable_penetration_year1,
        # savings_year1, savings_lifetime, capex, $/kWh_saved_lifetime
    best_by_objective: ConfigFullResult
    pareto_front: list[ConfigFullResult]            # (npv, renewable_penetration_year1)

@dataclass
class ConfigFullResult:
    year1: Year1Result
    capex_aud: float
    opex_by_year: list[float]
    savings_by_year: list[float]                    # one entry per project year
    npv_aud: float
    irr: Optional[float]
    payback_years: Optional[float]
    network_fy_fallback_years: list[int]            # FYs where network price had to escalate (§5.1)
```

### 7.5 Project-life replay using the year-1 dispatch pattern (`optimiser/replay.py`)

For each project year *y* in 1..project_life-1:

1. Build the year-*y* calendar window: `start_y = project_start + relativedelta(years=y)`, `end_y = start_y + relativedelta(years=1)`.
2. Build a calendar map from the year-1 stamped index → year-*y* dates using the same weekday/weekend-preserving algorithm (§7.2). Most pairs are 1:1 shifts of 365 days; leap-year transitions cause 1-day adjustments.
3. Re-stamp the year-1 dispatch series (`bess_charge_kwh`, `bess_discharge_kwh`, `solar_ac_kwh`, `load_kwh`) onto the year-*y* calendar.
4. **Apply degradation**:
   - Solar: multiply `solar_ac_kwh` by `(1 - solar_degradation_pct/100)^y`.
   - BESS energy capacity: multiply effective BESS throughput by `(1 - bess_degradation_pct/100)^y`. If `augmentation_year` is set and *y* ≥ augmentation, reset to 100%.
   - When BESS capacity is reduced, the **dispatch pattern's energy throughput must be clipped** proportionally. Implement as: `bess_charge_kwh_y = bess_charge_kwh × capacity_factor_y`, same for discharge. SoC trajectory rescales by the same factor.
5. **Recompute grid import/export** for year *y* from the degraded series:
   `grid_import_y[t] = max(0, load[t] − solar_ac_y[t] + bess_charge_y[t] − bess_discharge_y[t])`
   `grid_export_y[t] = max(0, solar_ac_y[t] − bess_charge_y[t] − load[t] + bess_discharge_y[t])` capped at export limit.
6. Run the cost stack on year-*y* import/export with **year-*y* prices** (FY/CY/Cap-year resolution against year-*y* dates).
7. `savings_y = baseline_cost_y − with_system_cost_y`, where `baseline_cost_y` is computed by running the cost stack on the **un-modified** load (no solar, no BESS) under year-*y* prices.

This replay is pure arithmetic — no optimiser, no LP solve. It's ~1000× faster than re-dispatching.

#### When the year-1 dispatch is approximately optimal for year *y*

The year-1 dispatch is approximately optimal for year *y* when:
- TOU windows are unchanged (typical — WP TOU structures change rarely).
- Price *ratios* between peak/off-peak are roughly preserved (escalation usually applies uniformly).
- IRCR peak-coincidence pattern is similar (load shape unchanged → coincidence unchanged).

When these break — e.g., a large change in peak-vs-off-peak ratio — the year-1 dispatch becomes suboptimal. Flag this in the report: if escalation rates differ across TOU windows by more than 20%, warn that the year-1 dispatch may not be optimal for later years and recommend a sensitivity rerun with a year-N dispatch.

### 7.5A Capex calculation, including small-scale STC discounts and augmentation

Capex is computed for each candidate configuration as follows.

#### 7.5A.1 Base capex (year 0, AUD nominal at `base_fy_end`)

```
capex_solar      = capex_solar_per_kw × solar.dc_kw
capex_bess_energy = capex_bess_per_kwh × bess.energy_kwh
capex_bess_power  = capex_bess_per_kw  × bess.power_kw
capex_bos         = capex_bos_fixed
```

#### 7.5A.2 Small-scale STC capex discounts (threshold-gated)

These reflect the federal small-scale renewable schemes (SRES for solar, the Cheaper Home Batteries Program for BESS). They are applied as **direct capex offsets at year 0**, gated by a **strict size threshold** and the **STC scheme phaseout year** (§5.3, `stc.phaseout_year`, default CY2031).

```python
def small_scale_solar_discount(solar_dc_kw: float, project_start_cy: int, finance: FinanceConfig, stc: STCConfig) -> float:
    """Return $ discount applied to solar capex at year 0."""
    if solar_dc_kw >= 100.0:
        return 0.0
    if project_start_cy >= stc.phaseout_year:
        return 0.0
    return finance.solar_stc_discount_per_kw * solar_dc_kw

def small_scale_bess_discount(bess_energy_kwh, install_year, install_month, stc_price, phaseout_cy) -> float:
    """BESS STC rebate at year 0 — CER Cheaper Home Batteries Program.

    STCs = floor(effective_kwh × factor); rebate = STCs × stc_price.
    `factor` is the deeming rate for the install period (9.3 in 2025 → 6.8 from
    1 May 2026 → 2.1 by end-2030, then 0 at/after phaseout_cy). `effective_kwh`
    is tapered by capacity band from 1 May 2026 (0-14 @100%, 14-28 @60%,
    28-50 @15%), else flat on the first 50 kWh. Systems > 100 kWh earn $0.
    """
    ...
```

**Solar defaults (unchanged):**
- `solar_stc_discount_per_kw = 250.0` (=$0.25/W) for solar systems **strictly <100 kW DC**, a **hard cliff at 100 kW**. A 99 kW PV system receives $24,750 ($250 × 99); a 100 kW PV system receives $0. Goes to 0 in CY2031+ (synchronised with `stc.phaseout_year`).

**BESS STC rebate (CER Cheaper Home Batteries Program):**
- `bess_stc_price_per_certificate = 37.0` ($/STC), user-overridable.
- Deeming factor declines by install date; tapered capacity bands (14/28/50 kWh) apply from 1 May 2026. Certificates are whole (floored). Rebate is **held flat from 50→100 kWh** (bands cap at 50 kWh of eligible capacity) and is **$0 above 100 kWh**. Goes to $0 for installs in/after `stc.phaseout_year` (scheme ends after 2030).
- Worked example: a 50 kWh battery installed July 2026 (factor 6.8) earns `floor(14×6.8 + 14×6.8×0.6 + 22×6.8×0.15) = floor(174.76) = 174` STCs → $6,438 at $37/STC.
- Boundary: 100 kWh **inclusive** still earns the rebate; strictly above 100 kWh is $0 (unlike the solar strict-<100 cliff).

**TUI implications for the sweep heatmap:**
- The (solar_kw, bess_kwh) heatmap will show a **discontinuity** at solar_kw = 100 and bess_kwh = 100 because of the cliff.
- Display a horizontal/vertical reference line in the heatmap at these thresholds.
- In the ranked results table, when a configuration is just-below threshold (e.g. 95–99 kW solar, 95–99 kWh BESS), show a "*Eligible for small-scale STC discount*" badge.
- When a configuration is just-above the threshold (e.g. 100–105 kW solar), display a hint: "*Sizing at 99 kW would qualify for $X STC discount, reducing capex by Y%.*" — this is the kind of nudge that genuinely changes designs.

**Why "strictly <100" for solar, not "≤100":** the regulatory definition for small-scale *solar* uses a strict less-than. A 100.000 kW system is a "large-scale" system for SRES purposes. We follow the regulatory boundary exactly — the implementing agent must not use `<=` for solar. (BESS uses the CER battery eligibility boundary instead: **≤100 kWh inclusive** earns the rebate, strictly above 100 kWh earns $0.)

#### 7.5A.3 Total capex at year 0

```
capex_year_0 = capex_solar + capex_bess_energy + capex_bess_power + capex_bos
             − small_scale_solar_discount
             − small_scale_bess_discount
```

If `project_start_fy > base_fy_end`, escalate the **entire** `capex_year_0` (including discounts) by `opex_escalation_pct` to the start FY.

#### 7.5A.4 BESS augmentation capex (mid-project)

If `bess.augmentation_year` is set to year *N* > 0:
1. At project year *N*, the BESS energy capacity is restored to 100% nameplate (§7.5 step 4).
2. An augmentation capex spike occurs in the cash flow at year *N*:

   ```
   augmentation_capex_year_N = (
       bess.augmentation_capex_per_kwh
       × bess.energy_kwh
       × (1 + opex_escalation_pct/100)^N
   )
   ```
3. Default `augmentation_capex_per_kwh = 0.0`. With this default, augmentation is a "free reset" — useful for upper-bound NPV sensitivity tests only. **The user must enter a non-zero value for realistic project economics.** The TUI surfaces a warning when augmentation_year is set but augmentation_capex_per_kwh is 0: "*Augmentation reset at year N has zero capex — set augmentation_capex_per_kwh in your BESS config for a realistic estimate.*"
4. The augmentation capex is **not** eligible for any small-scale STC discount (the discounts are one-time at year 0).
5. The augmentation capex is added as a negative cash flow at year *N* in the NPV calculation.

#### 7.5A.5 Acceptance criteria

- A 50 kW solar system at year-0 capex of $80,000 (= 50 × $1,600) receives a $12,500 discount (= 50 × $250) — final $67,500.
- A 100 kW solar system receives **$0** discount (strict cliff).
- A 99.99 kW solar system receives $24,997.50 discount (just under the cliff).
- A 50 kWh BESS receives a $15,000 discount (= 50 × $300).
- A 100 kWh BESS receives $0 discount.
- A project starting in CY2031 receives $0 discount for both solar and BESS regardless of size.
- Setting `bess.augmentation_year=10, bess.augmentation_capex_per_kwh=400` on a 200 kWh BESS produces a cash outflow of `200 × 400 × (1.025)^10 ≈ $102,400` at year 10, in addition to the year-0 capex.
- The sweep heatmap shows visible discontinuities at solar_kw=100 and bess_kwh=100 when discounts are enabled, and these go away when both discounts are set to $0.

### 7.6 Objective handling

Both objectives operate on the **project-life metrics** (since every config now has full finance):

- **`max_npv_savings`**: maximise `npv_aud`.
- **`max_renewable_with_min_irr`**: maximise `renewable_penetration_year1` subject to `irr ≥ min_irr_for_renewable_obj`. If no config meets the floor, surface the closest configs and flag.

`renewable_penetration_year1` is reported as the year-1 figure (the most meaningful one — it's what the system actually achieves before degradation). A separate `renewable_penetration_lifetime` weighted-average is also computed and exposed.

### 7.7 LP and Bayesian alternatives (optional)

For advanced users via TUI toggles:

- **LP sizing** (`scipy.optimize.differential_evolution` over solar_kw, bess_kw, bess_kwh) — finds a single best point. Use case: sub-step-resolution refinement. Not the default.
- **Bayesian** (`scikit-optimize`'s `gp_minimize`) — large search spaces. Documented as advanced. Not the default.

Both still use the year-1 dispatch + project-life replay model from §7.3–7.5.

### 7.8 Sweep result surfacing

The TUI Results screen (§8.1 #8) renders:
- A **heatmap selector** with metrics: `npv`, `irr`, `payback_years`, `renewable_penetration_year1`, `savings_year1`, `savings_lifetime`, `$/kWh_saved_lifetime`. Users flip between heatmaps over the same (solar × BESS) grid.
- A **ranked table** of top configs by the active objective, with sortable columns.
- The **Pareto front** of (NPV, renewable %).
- A **drill-into-config** action that opens the selected cell's full dispatch detail, including the project-life year-by-year savings stream and the calendar-map CSV.
- A **calendar-map preview**: a small visualisation showing how source dates were mapped to year-1 dates, for transparency.

### 7.9 Acceptance criteria

- A 21×21 (=441) scenario sweep with year-1 rule-based dispatch + full project-life finance for every config completes in **under 2 minutes** on a 4-core laptop.
- The same sweep with year-1 LP dispatch completes in under 1 hour (LP solve dominates per-config time; replay is negligible).
- The zero-system config (`solar_kw=0, bess_kwh=0`) returns `savings=0` for every year, `npv=0, irr=None, payback=None, renewable_penetration_year1=0%`.
- Doubling `solar_kw` at zero BESS roughly doubles `renewable_penetration_year1` (sub-linear due to export limits / curtailment — flag if super-linear, that's a bug).
- The 2-D metric grids surface visually (heatmap in TUI, PNG in PDF report, interactive Plotly in HTML). Each cell shows the full ConfigFullResult metrics on inspection.
- The calendar map preserves day-types exactly: assert that no weekday in target maps to a weekend in source (or vice versa), across all 365 target dates.
- Re-running the sweep with identical inputs produces an identical SweepResult byte-for-byte (deterministic).

---

## 8. TUI (`tui/`)

### 8.1 Screens (Textual `Screen` subclasses)

1. **Home** — project new/open/save, recent projects, status bar.
2. **Load input** — file picker, NEM12 vs CSV toggle, NMI/suffix selection, preview chart (rich `Sparkline` of weekly average), validation summary (% non-A quality flags, gaps, etc.).
3. **Site & tariff** — pydantic-backed form for `SiteStandingData` + `current_tariff` dropdown (read from `wp_tariff_calculator/tariff_structures/`). Show eligibility check result inline using `calculate_tariff_eligibility`.
4. **Solar input** — `SolarConfig` form; profile source picker; if PVGIS/NASA POWER, lat/lon picker; preview annual yield estimate.
5. **Cost stack** — read-only display of each component (energy / export / LGC / STC / IRCR / ESS / market fees / renewable product / losses) showing the year-by-year resolved series in tables. Shows the path to the currently-loaded cost-stack YAML and provides an **"Open in YAML editor"** button (`Ctrl-E`) that launches the second TUI (§8B) on that file. After the editor exits, the cost-stack YAML is reloaded and the resolved displays refresh. Also shows a **running estimate of baseline annual cost** in a side panel that updates whenever the YAML is reloaded.
6. **BESS config** — `BESSConfig` form, both dispatch strategies toggleable.
7. **Optimiser** — `OptimiserConfig` form, search-space preview ("X configurations to evaluate, est Y minutes"), big **Run** button.
8. **Results** — three-pane layout:
   - Left: ranked table of top-20 configurations (sortable by NPV, IRR, payback, renewable%).
   - Top-right: ASCII heatmap of NPV across (solar_kw × bess_kwh) at the best bess_kw slice.
   - Bottom-right: cost-stack waterfall for the selected configuration.
   - Footer: Pareto front, LP-vs-Rule gap, "export report" actions.

### 8.2 Widgets
- `IntervalDataPreview` — sparkline of load with stats (annual kWh, peak kW, load factor, top-10 peak intervals).
- `CostStackWaterfall` — rich-text bar chart of each cost-stack component.
- `OptimiserProgress` — progress bar with current config under evaluation.

### 8.3 State & persistence
- A `Project` model (pydantic) holds all configs + file paths. Save to `project.json`. Load profiles persist as Parquet alongside.
- All long-running operations (load LP solve, PVGIS fetch, full grid search) run in Textual `@work` async workers. UI must remain responsive — never block the event loop.

### 8.4 Acceptance criteria
- App launches, all screens reachable, all forms validate against pydantic models.
- A full happy-path run (load CSV → defaults → 100-config grid → results) completes and exports without crashing.
- Keyboard-only navigation works (no mouse required).

---

## 8B. Cost-stack YAML editor TUI (`tui_yaml/`)

A second, separate Textual app for editing the cost-stack YAML (§5A.2) without leaving the terminal. Aimed at users who don't want to handle YAML indentation, who want field-level validation as they edit, and who want to see the resolved (post-escalation) values for any series before saving.

### 8B.1 Why a second app, not a screen in the main one

- **Separation of concerns**: the main optimiser TUI is built around running sweeps and viewing results. Editing inputs is a different cognitive task and benefits from a dedicated UI.
- **Reusable in isolation**: organisations often have a "data analyst" role that prepares cost-stack YAMLs and an "engineer" role that runs sweeps. The editor can be used standalone.
- **Faster iteration**: someone tuning a cost-stack scenario shouldn't have to navigate through load profiles, site standing data, etc.
- **Shared code**: the apps share pydantic models, validation, the FY/CY/Cap-year resolver, and Textual widgets. Code duplication is minimal.

### 8B.2 Entry point and invocation

Console script: `wem-yaml-editor [path/to/cost_stack.yaml]`.

If no path is given, the editor opens the shipped template (`wem_solar_bess_optimiser/data/cost_stack_template.yaml`) as read-only and prompts the user to "Save As" to create their own copy. The main optimiser TUI's "Cost stack" screen (§8.1 #5) also gains an **"Open in YAML editor"** button that launches this app on the project's current cost-stack YAML path.

### 8B.3 Layout

Standard two-pane Textual layout:

```
┌─────────────────────────────────────────────────────────────────────────────┐
│  wem-yaml-editor    |  cost_stack_baseline.yaml   |   [unsaved changes]     │
├──────────────────────────┬──────────────────────────────────────────────────┤
│  Tree                    │   Detail / form                                   │
│                          │                                                   │
│  metadata                │   energy.tou_windows[0]  ("peak")                 │
│  energy                  │                                                   │
│    flat_rate_fy          │   name:             [peak              ]         │
│  > tou_windows           │   start_hhmm:       [15:00             ]         │
│      [0] peak            │   end_hhmm:         [21:00             ]         │
│      [1] off-peak        │   days_of_week:     ( ) weekdays  (•) all        │
│    spot_csv_path         │                                                   │
│  export_pricing          │   rate_fy:                                        │
│  lgc                     │     unit:                [$/MWh        ]         │
│  stc                     │     escalation_rate_pct: [2.5          ]         │
│  ircr                    │                                                   │
│  ess                     │     by_fy_end:                                    │
│  market_fees             │     ┌──────┬──────────┐                           │
│  renewable_product       │     │ FY   │ Value    │                           │
│  losses                  │     ├──────┼──────────┤                           │
│                          │     │ 2026 │ 180.00   │                           │
│                          │     │ 2027 │ 188.00   │                           │
│                          │     │ 2028 │ 195.00   │                           │
│                          │     └──────┴──────────┘                           │
│                          │     [+ Add year]  [− Remove selected]              │
│                          │                                                   │
│                          │   Resolved (project life, after escalation):      │
│                          │     2029 → 199.88     2034 → 226.13                │
│                          │     2030 → 204.87     2035 → 231.79                │
│                          │     ... (collapsible, full 25-year preview)        │
│                          │                                                   │
├──────────────────────────┴──────────────────────────────────────────────────┤
│  [Ctrl-S] Save  [Ctrl-Z] Undo  [Ctrl-Y] Redo  [F2] Text view  [F5] Validate │
└─────────────────────────────────────────────────────────────────────────────┘
```

### 8B.4 Widgets

#### Tree (left pane)
A Textual `Tree` widget showing the YAML structure. Nodes are populated from the loaded YAML's keys (preserving order). Nested keys become child nodes. Year-keyed dicts are shown as a single leaf node (the year-by-year detail goes in the right pane). Modified-but-not-saved nodes show a `●` indicator. Validation-failing nodes show a `✗` indicator.

#### Detail pane (right)
The right pane content depends on which tree node is selected:
- **Scalar leaves** (str, int, float, bool): an appropriate `Input` widget (`Input` for str/number, `RadioSet` for `Literal`, `Switch` for bool).
- **`FYRateSeries` / `CYRateSeries` / `CapYearRateSeries`**: a sub-form with three sections:
  1. Scalar fields (`unit`, `escalation_rate_pct`) as `Input` widgets.
  2. A `DataTable` of year → value rows, with `[+ Add year]` and `[− Remove selected]` buttons. Years validated as int; values as float.
  3. A read-only **"Resolved" panel** showing the year-by-year resolved values across the project life (using `FinanceConfig.project_life_years` from the main app's config, defaulting to 25 if no project is loaded). Years inside `by_*` show the raw value; years beyond show `last × (1 + esc)^n` computed live as the user edits.
- **TOU window list** (`tou_windows`): a `ListView` of windows. Selecting a window opens its detail; window-level actions add/remove/reorder.

#### Status bar
Shows: filename, unsaved-changes flag, last-validated timestamp, validation-error count.

### 8B.5 Persistence — comment preservation

Standard `pyyaml` round-tripping **destroys comments, blank lines, and key ordering**. This is unacceptable for a config file that ships with explanatory comments and a deliberate top-to-bottom flow.

Use **`ruamel.yaml`** (add to dependencies) with `RoundTripLoader` and `RoundTripDumper`. This preserves:
- Comments (inline and full-line)
- Blank lines between blocks
- Key insertion order
- Anchor/alias references
- Numeric precision (e.g. `1.0000` stays as `1.0000`, not `1.0`)

On save, the editor writes only the keys that have been modified — using `ruamel`'s in-place mutation API on the loaded document. Untouched keys (including their comments) come through verbatim.

### 8B.6 Validation

Two layers:

**Per-field, on commit (when user leaves a field):**
- Numeric range checks (e.g. `escalation_rate_pct` between -50 and 100; year keys between 1990 and 2100).
- Type checks (e.g. `start_hhmm` matches `HH:MM` format).
- Literal-set checks (e.g. `days_of_week` ∈ `{weekdays, weekends, all}`).

**Full-document, on save (or `F5`):**
- Run the pydantic loader (`cost_stack/yaml_loader.py` — §5A.3). Surface all validation errors with their YAML line numbers and the corresponding tree path. Refuse to save if any error is present, **unless** the user explicitly chooses "Save with errors" (the file is then tagged `# INVALID — load will fail` as a comment at the top, preserved on next open).

Per-field validation results are shown inline below the field. Document-level results are shown in a modal on save.

### 8B.7 Undo / redo

In-memory stack of YAML document snapshots, capped at 50 entries. `Ctrl-Z` / `Ctrl-Y`. Cleared on save. This is essential — the tree-navigated form makes accidental edits easy.

### 8B.8 Text-view mode

`F2` toggles between **structured-form mode** (default) and **text-view mode**: the right pane becomes a `TextArea` containing the raw YAML. Edits in text-view mode write back to the in-memory document on `F2`-out, re-validating. Power users who prefer raw YAML can work entirely in text mode; the structured mode coexists.

### 8B.9 Multi-file workflow

The editor opens one YAML at a time. To compare two scenarios:
- The TUI supports opening the same YAML at two paths in **side-by-side mode** (`F3`). Useful for "optimistic vs pessimistic" pairs.
- Each side shows its own tree and form; saves go to their own files.

Sensitivity-study templates (`cost_stack_optimistic.yaml`, `cost_stack_pessimistic.yaml`, `cost_stack_high_renewable.yaml` — §5A.6) are pre-shipped and openable from a **"New from template"** action.

### 8B.10 Keyboard shortcuts

| Key | Action |
|---|---|
| `Ctrl-S` | Save |
| `Ctrl-Shift-S` | Save As |
| `Ctrl-O` | Open file |
| `Ctrl-Z` / `Ctrl-Y` | Undo / Redo |
| `F2` | Toggle text view |
| `F3` | Open second file in side-by-side mode |
| `F5` | Validate full document |
| `Tab` / `Shift-Tab` | Navigate fields within the right pane |
| `←` / `→` | Collapse / expand tree nodes |
| `↑` / `↓` | Navigate tree nodes |
| `Esc` | Discard current field edit |
| `Ctrl-Q` | Quit (prompts if unsaved) |

### 8B.11 Package layout

```
wem_solar_bess_optimiser/
├── src/wem_solar_bess_optimiser/
│   ├── tui_yaml/                       # NEW — second TUI
│   │   ├── __init__.py
│   │   ├── app.py                      # entry point: wem-yaml-editor
│   │   ├── screens/
│   │   │   ├── editor.py               # main two-pane editor
│   │   │   ├── side_by_side.py         # F3 mode
│   │   │   └── validation_modal.py
│   │   └── widgets/
│   │       ├── yaml_tree.py            # tree synced to ruamel doc
│   │       ├── series_editor.py        # FY/CY/Cap-year series form
│   │       ├── tou_window_list.py
│   │       ├── resolved_preview.py     # read-only escalated-values panel
│   │       └── status_bar.py
│   └── ... (existing modules)
```

Both TUIs (`tui/` and `tui_yaml/`) import from `domain/`, `cost_stack/yaml_loader.py`, and `cost_stack/stack.py`. No code is duplicated.

### 8B.12 Acceptance criteria

- `wem-yaml-editor` launches with no arguments and opens the shipped template read-only.
- `wem-yaml-editor path/to/foo.yaml` launches with that file loaded; opens on the first node of the tree.
- Editing a single field, saving, then re-opening produces a YAML file that differs from the original only in the edited line. **All other lines, comments, and blank lines are byte-identical** (this is the comment-preservation test).
- Adding a new year to an `FYRateSeries`'s `by_fy_end` dict and saving produces correct YAML output (proper indentation, integer key, float value).
- Removing a year from a series and re-resolving the preview shows the next year is correctly escalated from whatever remains.
- A YAML with a deliberate type error (e.g. `escalation_rate_pct: "twenty"`) shows a clear validation error on `F5` with the right line number and refuses to save without the explicit override.
- `Ctrl-Z` after 5 sequential field edits walks back through all 5 edits in reverse order; `Ctrl-Y` re-applies them.
- Side-by-side mode (`F3`) shows both files independently editable; saves only affect the file in focus.
- Quitting with unsaved changes prompts; quitting with no changes exits silently.
- Launching the editor from inside the main optimiser TUI (§8.1 #5 "Open in YAML editor" button) suspends the main app, runs the editor, and returns to the main app on quit with the YAML reloaded.

### 8B.13 Out of scope for the YAML editor

- Editing the network-charges price-list files (`data/price_lists/<FY>/*.npy` etc.) — these are vendored binaries derived from the WP xlsx (§10A). Editing them by hand is unsupported; use the price-refresh procedure instead.
- Editing project finance config or sweep config — these are stored as Python state in the main optimiser TUI. A follow-on version of the YAML editor could be extended to handle a `finance.yaml` and `sweep.yaml` if you decide to make those persistent, but the framework is built to make this extension a 1-day job.
- Real-time multi-user editing (Google-Docs-style). The editor is single-user; concurrent edits across two terminals would result in last-write-wins.

---

## 9. Exporters (`io/exporters.py`)

### 9.1 CSV
- `interval_results_<config_id>.csv` — 30-min: load, solar_ac, bess_charge, bess_discharge, soc, grid_import, grid_export, $energy, $network_marginal_estimate, $lgc, $stc, $ircr, $ess, $market_fees, $renewable_product, $total.
- `annual_summary.csv` — one row per evaluated config: all input dimensions + all output metrics.
- `cost_stack_breakdown.csv` — per-component annual $ and $/MWh effective.

### 9.2 HTML
- Single self-contained HTML (Jinja2 template) with embedded Plotly charts: NPV heatmap, dispatch sample-week, cost-stack waterfall, Pareto front.
- Includes a methodology section auto-generated from the input configs.

### 9.3 PDF
- ReportLab-based 8-page exec summary: cover, inputs, recommended config, sensitivity, methodology, disclaimers. Matplotlib charts embedded as PNG.

### 9.4 Acceptance criteria
- All three formats produced for the sample run without errors.
- HTML opens in a browser with all charts rendered (no missing JS/CDN dependencies — use Plotly's inline mode).

---

## 10. Testing strategy

### 10.1 Unit
- Each cost-stack component: golden-file tests against a 1-week synthetic input.
- BESS state model: charge→hold→discharge cycle, RTE conservation.
- LP dispatch on toy problem with known closed-form optimum.
- Finance: NPV/IRR against `numpy_financial` reference values.

### 10.2 Integration
- End-to-end: synthetic load + synthetic solar + default cost stack + small grid search → assert NPV is positive, renewable % between 0 and 100, no crashes.
- Round-trip: project save → load → re-run → identical results.

### 10.3 Property-based
- Use `hypothesis` for: LP dispatch never violates SoC bounds, never makes import < 0, never has charge AND discharge in same interval (with reasonable price differentials).

---

## 10A. Refreshing Western Power prices from 2024/25 → 2025/26

The upstream repo ships with the **2024/25** unbundled pricing tables baked into `wp_tariff_calculator/price_list/`. Tariff *structures* (the JSON files in `tariff_structures/`, e.g. RT5's TOU windows) **have not changed** for 2025/26 — only the *prices* in the unbundled tables have. The refresh is therefore a data-only update.

The build agent must perform this refresh as part of the initial scaffold (before any cost-stack work), and the result must be vendored into the new package so it does not depend on the upstream's stale data files.

### 10A.1 Source-of-truth artefacts (2025/26)

From <https://www.westernpower.com.au/about/what-we-do/regulation/network-access-prices/> (approved by the ERA 16 May 2025):

| Artefact | URL |
|---|---|
| 2025/26 Price List (PDF, reference for sanity checks) | `https://www.westernpower.com.au/49b303/siteassets/documents/network-access-prices/2025-26-price-list.pdf` |
| **2025/26 Unbundled pricing tables (XLSX, primary input)** | `https://www.westernpower.com.au/49b2d4/siteassets/documents/network-access-prices/unbundled-pricing-tables-2025-26.xlsx` |
| 2025/26 Reference tariff change forecast (PDF) | `https://www.westernpower.com.au/49b303/siteassets/documents/network-access-prices/reference-tariff-change-forecast-2025-26.pdf` |

Note: WP rotates content-hash URLs occasionally. Confirm the URLs from the index page above before downloading; if the path has rotated, scrape the page for `unbundled-pricing-tables-2025-26.xlsx` and follow the current link.

### 10A.2 Refresh procedure

The upstream provides a Jupyter notebook `wp_tariff_calculator/price_list/WP Tariff Extractor.ipynb` that converts the xlsx into the `.npy` record arrays plus `table_to_filename_mapping.json` and `tariff_to_table_mapping.json`. The notebook is keyed on the literal filename `unbundled-pricing-tables-2024-25.xlsx`.

**Do not** modify the upstream package. Instead, build a script at:

```
wem_solar_bess_optimiser/data/price_refresh.py
```

that:

1. Downloads the 2025/26 xlsx from the URL above to `wem_solar_bess_optimiser/data/price_lists/2025-26/unbundled-pricing-tables-2025-26.xlsx`.
2. Validates the SHA-256 against a pinned value stored in `wem_solar_bess_optimiser/data/price_lists/2025-26/checksums.json` (the first run records the hash; subsequent runs verify). This is the integrity tripwire — if WP silently re-publishes a revised xlsx, we fail loud rather than silent.
3. Runs the same extraction logic as the upstream notebook (port the notebook cells into a deterministic Python function — do not call the notebook). The extractor must:
   - Read sheet 1, cols B:K, find the row containing `"price list"` to anchor the parse.
   - Walk rows; on each `Table 8.x` header capture the table name and any `RT\d+` codes mentioned; on each blank row close the current table.
   - Sub-table handling: `Table 8.4` splits into `8.4_2`, `8.4_3`, `8.4_4` (multiple sub-tables per RT — the upstream code uses a `sub_table` counter; preserve this).
   - Skip header rows containing `"Energy Rates"`, `"Demand Rates"`, `"END"`.
   - Write each table to `.npy` via `numpy.save(..., df.to_records(index=False))`.
4. Produces `table_to_filename_mapping.json` and `tariff_to_table_mapping.json` identical-in-structure to the 24/25 ones.
5. Also copies/converts the three CSV-based tables (`Table 8.12`, `Table 8.13`, `Table 8.14_metering_service`, `Table 8.15_metering_reference_service`, `Table 8.17_fixed_administration_charge`, `Table 8.18_lv_prices_rt8`). These are extracted **manually** in 24/25 (the notebook only handles the `8.x_bundled_tariffs.npy` tables; the CSVs were extracted by hand). For 25/26, write CSV extractors that find each table in the xlsx by name and write to CSV in the same column structure.

### 10A.3 Wiring the new prices into `wp_tariff_calculator`

The upstream calculator hard-codes its data directory at the package root:

```python
# load_data.py
def load_table811(filename: str = 'Table 8.11_bundled_tariffs.npy'):
    return np.load(f"wp_tariff_calculator/price_list/{filename}", allow_pickle=True)
```

To swap in 25/26 prices without forking the upstream, build a **price-list path resolver** in `cost_stack/network.py`:

```python
import wp_tariff_calculator.load_data as _ld
from pathlib import Path

_OUR_PRICE_LIST_25_26 = Path(__file__).parent.parent / "data" / "price_lists" / "2025-26"

def _patch_upstream_price_list_paths():
    """Redirect upstream price-list reads to our vendored 2025/26 directory."""
    # Strategy: shadow each loader function with a wrapper that rewrites the path.
    # Affected loaders identified in upstream load_data.py:
    #   - load_price_list_tables       (uses table_to_filename_mapping.json)
    #   - load_metering_service_table  (Table 8.14)
    #   - load_metering_m_service_table (Table 8.15)
    #   - load_table811                (Table 8.11)
    #   - load_table_812_813           (Table 8.12, 8.13)
    #   - load_table_817               (Table 8.17)
    #   - load_table_818               (Table 8.18)
    # For each: wrap to read from _OUR_PRICE_LIST_25_26 instead of the upstream default.
    ...

_patch_upstream_price_list_paths()  # called at module import
```

Call `_patch_upstream_price_list_paths()` once at app startup (in `tui/app.py`'s `on_mount`, before any tariff calculation runs).

### 10A.4 Validation: 2025/26 must reconcile to the PDF

After refresh, run an automated reconciliation:

1. Pick three representative tariffs (e.g. RT4, RT5, RT19) and three representative rate fields per tariff (one daily, one energy, one demand).
2. Hard-code the expected values **read from the 2025/26 Price List PDF** into `tests/fixtures/expected_prices_2025_26.json`.
3. Test: load each tariff via the patched calculator, assert each price matches within 0.0001 c/kWh (or unit-appropriate tolerance).

This guards against silent extractor regressions caused by xlsx layout changes between FY (the WP xlsx layout has been stable across recent years, but is not contractually guaranteed).

### 10A.5 Future FY years

Generalise the directory structure to `data/price_lists/<YYYY-YY>/` and select the active FY via `ACTIVE_FY_PRICE_LIST` in `wem_solar_bess_optimiser/__init__.py`. The **2026/27** list has now been vendored and activated by exactly this procedure: register the source URL in `price_refresh.XLSX_URL_BY_FY`, run `python -m wem_solar_bess_optimiser.data.price_refresh --fy 2026-27`, add the reconciliation fixture, and bump `ACTIVE_FY_PRICE_LIST`. The prior FY directory stays vendored for multi-year runs.

The TUI must surface the **active FY price list** prominently on the home screen and in every exported report ("Network charges per Western Power 2026/27 Price List, effective 1 July 2026") so users know which prices were applied to a saved analysis.

### 10A.6 Acceptance criteria

- `python -m wem_solar_bess_optimiser.data.price_refresh` downloads, extracts, and writes all `.npy` + CSV + JSON files for 2025/26.
- All reconciliation tests in §10A.4 pass.
- The repo's existing `tests/sample_energy_interval_data.csv` produces a **different** (higher or lower per WP's published change) total network cost on RT5 under 25/26 than under 24/25 — and the delta matches the percentage change indicated in the *2025/26 Reference tariff change forecast* PDF for RT5, within 1%.
- The active FY string appears on the home screen and in every CSV/HTML/PDF export.

---

## 11. Upstream bugs in `wp_tariff_calculator` to patch

Patch via a small wrapper module `cost_stack/network.py`; do **not** fork the upstream repo unless we own it. The patches:

### 11.1 Hard-coded relative path
`cost_calcs.find_lowest_cost_tariff` uses `tariff_structures_path = "wp_tariff_calculator/tariff_structures"` — this only works if CWD is the repo root. Same pattern in `load_data.py` for `load_metering_service_table` and others (price-list paths are also relative).

**Fix:** monkey-patch at import time:
```python
import wp_tariff_calculator.cost_calcs as _cc
import wp_tariff_calculator.load_data as _ld
from pathlib import Path
_PKG_ROOT = Path(wp_tariff_calculator.__file__).parent
# rewrite the relative path constants where used
```
Or, cleaner: open a PR to the upstream that uses `importlib.resources` or `Path(__file__).parent`. Recommend the PR; ship the monkey-patch as the safety net.

### 11.2 Eligibility check side effects
`calculate_tariff_cost` prints to stdout on ineligibility — pipe through `suppress_eligibility_warning=True` from the optimiser (it can evaluate thousands of configs).

### 11.3 Thread pool inside thread pool
`calculate_tariff_cost` itself uses a `ThreadPoolExecutor`. Our optimiser will run many evaluations in parallel. Nested thread pools are fine in Python (GIL releases on pandas C calls), but **do not** use `ProcessPoolExecutor` at the optimiser level if the upstream is pickling DataFrames inefficiently — benchmark this early. If it's a bottleneck, switch the optimiser to threads and accept slower CPU-bound math, or refactor the inner calculator to be process-pool-friendly.

### 11.4 Tariff structures lack export/feed-in handling
The upstream calculator does not model export tariffs (REBS, DEBS in WA). Export revenue is computed in our `cost_stack/export_pricing.py` separately (see §5.2A) using the `feed_in_per_mwh_fy` series from the YAML, not via the upstream. Default $0/MWh; user-overridable. Document this clearly.

### 11.5 Acceptance criteria
- Calling `calculate_tariff_cost` from a CWD other than the repo root succeeds (after the patch).
- 1000 sequential `calculate_tariff_cost` calls do not leak threads or file handles (`resource.getrusage` flat).

---

## 12. Defaults reference card (Australia / SWIS, FY26 base)

These are starter values for the shipped YAML template (§5A.2) and for `domain/constants.py` (capex/opex, RTE, discount rate, etc.). **All values flow through user-editable inputs — never hard-code into business logic.**

| Item | Default (FY26 base) | Source / note |
|---|---|---|
| LGC RPP | 16.67% flat CY2025–CY2030, 0% from CY2031 | user-prescribed default |
| STC STP | 11.67% flat CY2025–CY2030, 0% from CY2031 | user-prescribed default |
| LGC spot | $2/certificate flat nominal CY2025–CY2030, $0 from CY2031 | user-prescribed default |
| STC spot | $40/certificate flat nominal CY2025–CY2030, $0 from CY2031 | user-prescribed default |
| STC phaseout | CY2031 | legislated |
| WEM RCP (Cap2026) | $160,000/MW/yr default; 2.5% escalation beyond | user-prescribed default |
| Energy (peak / off-peak / TOU) escalation | 2.5%/yr beyond last forecast year | user-prescribed default |
| Network FY-fallback escalation | 2.5%/yr beyond last vendored FY | when project life exceeds vendored price lists |
| SRCC loading | 26% CapYE 2026 → 21.25% → 16.50% → 11.75% → 7% by CapYE 2030, then 7% flat | user-prescribed declining path |
| TDL_Ratio, Total_Ratio | user-supplied (default 1.0 triggers warning) | AEMO settlement notice |
| ESS (FY26) | ~$1.50/MWh | AEMO ESS settlement, varies |
| Market fees (FY26) | ~$0.50/MWh | AEMO Market Fees determination |
| DLF LV (FY26) | 1.05 | Western Power loss factors register |
| DLF HV (FY26) | 1.02 | same |
| TLF (FY26) | 1.00 | Western Power TLF register |
| Discount rate (pre-tax nominal) | 10.5% | user-prescribed default |
| Solar capex (before STC discount) | $1,600/kW DC ($1.60/W) | user-prescribed default |
| Solar STC discount (small-scale, <100 kW DC) | $250/kW DC ($0.25/W); $0 from CY2031 | user-prescribed default; strict <100 kW cliff |
| BESS capex | $500/kWh + $250/kW | LFP 2024 indicative |
| BESS STC discount (small-scale, <100 kWh) | $300/kWh; $0 from CY2031 | user-prescribed default; strict <100 kWh cliff |
| Feed-in / export price | $0/MWh flat (no revenue) | user-overridable |
| BESS augmentation capex | $0/kWh (set explicitly when modelling augmentation) | user-overridable |
| Solar degradation | 0.5%/yr | Tier-1 modules |
| BESS degradation | 2%/yr | LFP, 1 cycle/day |
| Inverter efficiency | 98% | constant |
| BESS RTE | 84.6% (η = 0.92) | round-trip AC-to-AC |
| Solar yield (Perth) | 1650 kWh/kW/yr | PVGIS typical, fixed 30° N |

---

## 13. Out of scope (call out in the README)

- Network demand charge re-classification under post-BESS profiles where the customer changes **tariff class** mid-year (impossible per WP rules anyway — annual minimum on most).
- Tax (GST, depreciation, ITC if applicable). Optional: add a flag for "include depreciation tax shield" later.
- Multi-site portfolio optimisation. (Batch runs — CLI and web §17 — size
  each site **independently**; there is no joint optimisation across sites.)
- Real-time control / forecasting algorithms (only post-hoc dispatch).
- Reactive power dispatch by BESS (assume PF unchanged on grid imports post-BESS — recompute kVAh from kWh × tan(arccos(PF))).
- Embedded networks, parent-child meter aggregation.
- DER export controls beyond a simple cap (no dynamic operating envelopes).
- WEM bidirectional / VPP / FCESS revenue streams.

---

## 14. Build order (suggested PR sequence)

1. Repo scaffolding, pyproject, basic Textual app shell that does nothing. Tests run.
2. **2025/26 WP price-list refresh (§10A)** — download, extract, vendor, reconcile against the published PDF. Wire the upstream-path patches. This must be done **before** any cost-stack work, because every network calculation depends on it.
3. NEM12 + CSV parsers, with the 12-month coverage check. Acceptance: §3.5.
4. **Calendar map (§7.2, `utils/calendar_map.py`)** — deterministic weekday/Saturday/Sunday-preserving date mapping (no public-holiday handling). Acceptance: §7.2.5. Built before the optimiser because both year-1 evaluation and project-life replay depend on it.
5. **Cost-stack YAML schema, loader, and resolution algorithm (§5A)** — define pydantic models, write the YAML template, implement `resolve_rate` for FY/CY/Cap-year. Acceptance: §5A.7. This must precede any per-component cost code.
6. Cost stack components 1-by-1 in order: energy → LGC → STC → ESS → market fees → losses → renewable_product → IRCR (last, most complex) → network (wrapper, now using 25/26 prices and per-FY xlsx switching per §5.1). Acceptance: §5.9.
7. Solar profile sources. Acceptance: §4.3.
8. BESS state model + rule dispatch. Acceptance: §6.6 (partial).
9. LP dispatch. Acceptance: §6.6 (full).
10. **Year-1 evaluator (§7.3)** producing the dispatch-pattern artefact. Then **project-life replay (§7.5)** consuming it.
11. **Scenario sweep (§7.4)** — the default and headline sizing strategy. Acceptance: §7.9.
12. Optional: LP and Bayesian search alternatives (§7.7).
13. TUI screens 1–8 progressively, with the calendar-map preview on the Load Input screen. Acceptance: §8.4.
14. **YAML editor TUI (§8B)** — second console app `wem-yaml-editor`. Shares pydantic models, validation, and resolver with the main TUI; introduces `ruamel.yaml` for comment-preserving round-trips. Acceptance: §8B.12. Build after the main TUI is functional so the "Open in YAML editor" handoff from the cost-stack screen can be wired in the same PR.
15. Exporters, including `calendar_map.csv` in every export bundle. Acceptance: §9.4.
16. Upstream patches (§11) — actually do most of these in step 2; revisit any remaining items here.
17. Hardening: hypothesis tests, full integration test, profiling.

---

## 15. Notes specifically for the implementing agent

- **Active price list FY**: the tool runs on the **2026/27** Western Power Price List (effective 1 July 2026). All network calculations, all exports, and the TUI home screen must declare this. The prior **2025/26** list stays vendored for multi-year replay (reachable via `use_price_list_fy`); do not regress the default by accident.
- **The active-FY price-list state is thread-local** (`cost_stack/network.py`). Parallel batch sites (§17.4) each run a 20-year replay that briefly redirects to future FYs (falling back to escalation on `FileNotFoundError`); a module-level global here poisons concurrent sites' rate lookups. Any new mutable module-level state on a sweep code path must likewise be thread-local or locked.
- **Do not silently coerce or fill missing intervals.** Energy bills are wrong-by-orders-of-magnitude if you do. Always require explicit user action.
- **30-min vs kW**: a 30-min interval of 10 kWh = 20 kW average power. The repo uses kWh throughout; we follow suit, converting to kW only for IRCR demand allocation and BESS power limits.
- **Time zone**: AWST, no DST. Use tz-naive timestamps end-to-end; add an assertion early.
- **Marginal cost for LP**: when constructing `price[t]`, include every volumetric component (energy + losses-uplifted LGC + STC + ESS + market fees + renewable premium) plus the IRCR allocation only at the identified peak intervals. Network volumetric energy charges are TOU and also belong here. **Network demand charges go in via the monthly-kVA constraint trick (§6.4)** — not in `price[t]`.
- **Test on the repo's sample data first** before bringing in NEM12. The repo's `tests/sample_energy_interval_data.csv` is the canonical happy path.
- **When in doubt about a regulated value or methodology, do not guess — surface it as a required user input with the documented default and a citation in the help text.** This tool will be used to make capital decisions.

---

## 16. Open items still requiring user input

Most input questions raised during spec development have been resolved (see git history of this document). The following minor defaults remain at user discretion — all have sensible defaults baked into the spec, so the build can proceed without resolving them first; the user can override at any time via the YAML or TUI.

1. **DLF/TLF source**: spec defaults to user-entered values prefilled with voltage-based defaults (LV 1.05 / HV 1.02 / TLF 1.00). Alternative: auto-lookup by TNI from the Western Power Loss Factors register. Defer to user.
2. **NEM12 multi-NMI behaviour in TUI**: list NMIs, user picks one (default) or sums all. Defer to user.
3. **Tariff reselection during optimisation**: off by default for speed; flag `--reselect-tariff` enables it (~20× slower per FY). Defer to user.
4. **BESS reactive power**: spec assumes BESS is kW-only; reactive load post-BESS computed from `assumed_power_factor`. Alternative is full 4-quadrant PCS modelling. Defer to a future version.
5. **Year-N re-dispatch**: spec uses year-1 dispatch pattern replayed across project life. When TOU escalation is asymmetric >20%, a periodic re-dispatch (e.g. every 5 years) would improve accuracy. Defer to a future version; the spec already includes a warning when the asymmetry condition is met.

All other items raised during spec development are resolved and reflected in §2, §5, §5A, §7, §12, and the YAML template.

---

## 17. Self-hosted web app (`web/`) — site-first architecture

Added after the v1 build: a FastAPI + HTMX + SQLite front end (`wem-web`)
over the same engine. Server-rendered Jinja2 with HTMX partials — no SPA, no
build step. This section is the architecture of record for the **site-first
workflow** that replaced the original transient upload-and-run flow.

### 17.1 Entities and schema (v2, `web/db.py`)

Raw SQL, no ORM. WAL mode, `foreign_keys=ON`, single writer. Tables:

- `users`, `sessions` — argon2 password hashes, DB-backed cookie sessions.
- `assumption_versions` — versioned global cost-stack YAML; the active
  version is pinned to each new sizing run (`overrides_yaml` for per-run
  divergence).
- `sites` — **the unit of import**: `name`, `nmi`, `source_type`
  (NEM12/CSV), `load_filename`, preview metadata (`annual_mwh`,
  `period_start/end`), and standing data as first-class columns
  (`voltage`, `power_factor`, `tni`, `distance_to_substation_km`,
  `cmd_kva`). The load file lives durably at `DATA_DIR/sites/<id>/` —
  **exactly one file per dir** (the job executor picks `files[0]`).
- `batches` + `batch_sites` (join, `position`-ordered, `ON DELETE
  CASCADE`) — named groups of sites. Membership writes verify every site
  belongs to the batch owner (admins exempt).
- `jobs` — the single unit of work, discriminated by
  `(function ∈ sizing|tariff, kind ∈ single|batch)`, plus nullable
  provenance FKs `site_id` / `batch_id` (`ON DELETE SET NULL` — deleting a
  Site/Batch keeps run history).

Migrations are **additive only**: idempotent `CREATE TABLE IF NOT EXISTS`
plus `PRAGMA table_info`-guarded `ALTER TABLE ADD COLUMN`, gated on
`PRAGMA user_version` (v1 → v2 adds the three site/batch tables and the two
`jobs` columns without rewriting rows).

### 17.2 Site-first workflow

1. **Import → Site.** Uploads stage under `uploads/<uuid>/`; the preview
   parses the file exactly as a run would (coverage check, NMI listing for
   multi-NMI NEM12 with an HTMX re-preview on selection). Creating the Site
   copies the file into the durable site dir and consumes the staging dir.
   **Bulk import**: loose files or a ZIP (one folder per site) → one Site
   per project with editable names, default standing data, and an optional
   auto-created Batch. Multi-NMI files are rejected in bulk (import
   individually to pick the meter).
2. **Runs launch from Sites or Batches**, never from raw uploads. Single
   runs: `input_dir` = the site dir (durable → re-run always works);
   standing data prefills from the Site into the form and travels in
   `params_json.standing` (a `SiteStandingData` kwargs dict). Tariff and
   sizing share the same standing record.
3. **Batch runs snapshot a manifest.** `write_manifest` serialises the
   batch's membership at queue time to
   `batch_inputs/<uuid>/manifest.json`: per site — sanitised deduped
   project name, absolute load path (referencing the site dir, **never
   copied**), NMI, and standing kwargs. The job's `input_dir` points at the
   manifest dir. *Re-run* replays the same manifest (frozen membership +
   standing, live load data); a since-deleted site fails as one isolated
   project while the rest run.
4. **Deletion guards**: a Site cannot be deleted while it belongs to a
   Batch or has an active run; a Batch cannot be deleted mid-run. History
   survives via `ON DELETE SET NULL`.
5. **Hygiene**: `prune_batch_inputs` at startup removes manifest dirs not
   referenced by any job's `input_dir` and upload staging dirs older than
   24 h that no job references.

### 17.3 Execution model — bounded parallelism

All CPU-heavy work runs in **worker processes** (the sweep's
`ProcessPoolExecutor`); orchestration is in-process threads:

- A pool of `MAX_CONCURRENT_JOBS` worker threads claims queued jobs
  (atomic `UPDATE … WHERE status='queued'` + rowcount check).
- A batch job fans its sites across `BATCH_SITE_WORKERS` threads
  (`run_batch(projects=[BatchProject(...)], site_workers=…)`) — each
  project is loaded with **its own NMI** and priced under **its own
  `SiteStandingData`**.
- One process-wide `WorkerBudget(WORKER_BUDGET)`
  (`utils/concurrency.py`) caps total live sweep processes: every sweep
  reserves its `SWEEP_WORKERS` permits up front. `reserve(n)` is an
  **atomic all-or-nothing multi-permit acquisition** on a `Condition` —
  taking permits one at a time deadlocks (two threads each holding half).
  Oversized requests clamp to the budget. Invariant: the three knobs
  multiply out beneath the budget; the budget is the hard cap.
- **Cancellation** is cooperative: the progress callback polls
  `cancel_requested` and raises `JobCancelled` (subclass of the core
  `RunCancelled`), which `run_batch` re-raises instead of recording as a
  project failure; queued site futures are cancelled.
- **Progress** (`_Progress`) is thread-safe (one lock around log append +
  row update). Batch jobs derive `progress_pct` **only** from the
  `site_done [done/N]` counter — per-cell percentages from concurrently
  running sweeps would make the bar jitter between sites. Per-site
  messages are `[site-name]`-prefixed; finished sites stream into
  `result_json` (`partial: true`) so the job page renders a live
  checklist mid-run.
- **uvicorn stays at `--workers 1`**: the job pool is in-process and
  SQLite has a single writer.
- Thread-safety prerequisite: the active price-list FY is thread-local
  (§15) — required for concurrent multi-FY replays.

### 17.4 Engine extensions backing the web layer

- `api.run_sizing_sweep(site_standing=SiteStandingData | None)` — full
  standing record wins over the `voltage`/`power_factor` scalars; flows
  into tariff eligibility/pricing and `assumptions.json`'s `site` block.
- `batch.run_batch(projects=[BatchProject] | batch_inputs=dir, …)` —
  explicit specs (name, load_path, nmi, standing) or the CLI dir-scan
  fallback; `site_workers`, `worker_budget`, `on_project_done` as above.
  Serial defaults preserve CLI behaviour exactly.

### 17.5 Configuration (env-driven, `web/config.py`)

| Variable | Default | Meaning |
| --- | --- | --- |
| `DATA_DIR` | `./web_data` | single writable root (DB, `sites/`, `batch_inputs/`, outputs) |
| `SECRET_KEY` | `dev-insecure` | session-cookie signing |
| `COOKIE_SECURE` | `0` | set `1` behind TLS |
| `SWEEP_WORKERS` | `1` | processes per sizing sweep |
| `MAX_CONCURRENT_JOBS` | `2` | job worker threads |
| `BATCH_SITE_WORKERS` | `0` = auto (`budget // sweep`) | parallel sites per batch job |
| `WORKER_BUDGET` | CPU count | hard cap on live sweep processes |

### 17.6 Theming — single palette source

`branding.py` is the **only** place colour values live. Consumers:
`/static/tokens.css` (rendered from it at request time; light + dark token
sets — dark applies on `data-theme="dark"` or OS preference, persisted via
`localStorage` with a before-paint guard), `static/app.css` (uses only
`var()` tokens), `io/exporters.py` (HTML report styles, inline SVG/JS
charts, xlsx fills via `hex6()` bare-RRGGBB, PDF colours), and `batch.py`'s
cross-project summary. Reports remain standalone light-theme documents.
**No hex literals in new UI or exporter code** — source from `branding.py`.

### 17.7 Acceptance criteria

- `pytest tests/web` green, including: v1→v2 migration preserves seeded
  jobs rows and is idempotent; batch runs record **each site's own
  standing data** in its `assumptions.json`; a multi-NMI NEM12 site runs
  inside a batch; `WorkerBudget` serialises two `reserve(3)` calls on a
  budget of 4 without deadlock; two stub jobs execute concurrently;
  cancelling a parallel batch ends `cancelled` (not "succeeded with
  failures"); `prune_batch_inputs` removes orphans and keeps referenced
  dirs.
- The e2e smoke drives the real UI flow: upload → Site → run sizing and
  tariff → ZIP download; batch of two sites → per-site table +
  cross-site summary.
