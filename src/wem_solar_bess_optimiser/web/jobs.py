"""Background job workers: claim queued jobs from SQLite and run them.

A small pool of daemon threads (``max_concurrent_jobs``) executes jobs
concurrently; a batch job additionally fans its sites across a thread pool
inside :func:`~wem_solar_bess_optimiser.batch.run_batch`. All the CPU-heavy
sweep work happens in worker *processes*, and one shared
:class:`~wem_solar_bess_optimiser.utils.concurrency.WorkerBudget` caps the
total live sweep processes at ``worker_budget`` no matter how many jobs ×
sites are in flight — so the box is never oversubscribed.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import shutil
import threading
import time
import traceback
from contextlib import nullcontext
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from ..domain.types import SiteStandingData
from ..utils.concurrency import RunCancelled, WorkerBudget
from .config import Settings
from .db import connect, query_all, query_one

_CELLS_RE = re.compile(r"(\d+)/(\d+) cells \((\d+)%\)")
_PROJECT_RE = re.compile(r"\[(\d+)/(\d+)\]")

# Range kwargs arrive from params_json as lists; the API wants tuples.
_RANGE_KEYS = {"solar_kw_range", "bess_kwh_range"}


class JobCancelled(RunCancelled):
    """Cooperative cancel signal — subclasses the core RunCancelled so
    batch.run_batch re-raises it instead of recording a project failure."""


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def standing_from_params(params: dict) -> Optional[SiteStandingData]:
    """Build a SiteStandingData from a params_json ``standing`` dict."""
    standing = params.get("standing")
    if not standing:
        return None
    return SiteStandingData(**standing)


class _Progress:
    """Progress callback: appends to job.log, updates the jobs row, checks cancel.

    Thread-safe — a parallel batch calls this from several site threads at
    once. For batch jobs the progress %% comes only from the ``site_done``
    ``[done/N]`` counter; per-cell percentages from concurrently running
    sweeps would make the bar jitter between sites.
    """

    def __init__(self, settings: Settings, job_id: int, log_path: Path,
                 kind: str = "single"):
        self.settings = settings
        self.job_id = job_id
        self.log_path = log_path
        self.kind = kind
        self._lock = threading.Lock()
        self._last_cancel_check = 0.0
        self._cancelled = False

    def _check_cancel(self) -> None:
        now = time.monotonic()
        if now - self._last_cancel_check < 2.0:
            if self._cancelled:
                raise JobCancelled()
            return
        self._last_cancel_check = now
        with connect(self.settings.db_path) as conn:
            row = query_one(
                conn, "SELECT cancel_requested FROM jobs WHERE id = ?", (self.job_id,)
            )
        if row and row["cancel_requested"]:
            self._cancelled = True
            raise JobCancelled()

    def _pct_from(self, stage: str, msg: str) -> Optional[float]:
        if self.kind == "batch":
            if stage == "site_done":
                m = _PROJECT_RE.search(msg)
                if m:
                    done, total = int(m.group(1)), int(m.group(2))
                    return 100.0 * done / max(1, total)
            return None
        m = _CELLS_RE.search(msg)
        return float(m.group(3)) if m else None

    def __call__(self, stage: str, msg: str) -> None:
        pct = self._pct_from(stage, msg)
        with self._lock:
            with self.log_path.open("a", encoding="utf-8") as fh:
                fh.write(f"[{_now()}] {stage}: {msg}\n")
            with connect(self.settings.db_path) as conn:
                if pct is not None:
                    conn.execute(
                        "UPDATE jobs SET progress_stage=?, progress_msg=?, progress_pct=?, "
                        "progress_updated_at=? WHERE id=?",
                        (stage, msg, pct, _now(), self.job_id),
                    )
                else:
                    conn.execute(
                        "UPDATE jobs SET progress_stage=?, progress_msg=?, "
                        "progress_updated_at=? WHERE id=?",
                        (stage, msg, _now(), self.job_id),
                    )
        self._check_cancel()


# ---------------------------------------------------------------------------
# Execution
# ---------------------------------------------------------------------------


def _materialize_job_yaml(settings: Settings, job, out_dir: Path) -> Path:
    """Write the run's cost-stack YAML (override > pinned version > packaged default)."""
    from ..api import DEFAULT_COST_STACK_YAML

    target = out_dir / "cost_stack.yaml"
    if job["overrides_yaml"]:
        target.write_text(job["overrides_yaml"], encoding="utf-8")
        return target
    if job["assumptions_version_id"]:
        with connect(settings.db_path) as conn:
            row = query_one(
                conn,
                "SELECT yaml_text FROM assumption_versions WHERE id = ?",
                (job["assumptions_version_id"],),
            )
        if row:
            target.write_text(row["yaml_text"], encoding="utf-8")
            return target
    target.write_text(
        Path(DEFAULT_COST_STACK_YAML).read_text(encoding="utf-8"), encoding="utf-8"
    )
    return target


def _tuplify(params: dict) -> dict:
    return {
        k: tuple(v) if k in _RANGE_KEYS and isinstance(v, list) else v
        for k, v in params.items()
    }


def _load_file_for(job) -> Path:
    input_dir = Path(job["input_dir"])
    files = sorted(p for p in input_dir.iterdir() if p.is_file())
    if not files:
        raise FileNotFoundError(f"No input file in {input_dir}")
    return files[0]


def _read_manifest(input_dir: Path) -> Optional[dict]:
    """Batch jobs created from a saved Batch point input_dir at a manifest
    dir; legacy batch jobs point at an uploads dir of project subfolders."""
    path = input_dir / "manifest.json"
    if not path.is_file():
        return None
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        return None


def _manifest_projects(manifest: dict):
    """Yield (name, load_path, nmi, standing) tuples from a manifest."""
    for p in manifest.get("projects", []):
        standing = (
            SiteStandingData(**p["standing"]) if p.get("standing") else None
        )
        yield p["name"], Path(p["load_path"]), (p.get("nmi") or None), standing


def _append_partial_project(settings: Settings, job_id: int, entry: dict,
                            lock: threading.Lock) -> None:
    """Stream a finished site's summary into result_json mid-run so the job
    page can render a live per-site checklist. Overwritten with the full
    batch index when the job completes."""
    with lock:
        with connect(settings.db_path) as conn:
            row = query_one(conn, "SELECT result_json FROM jobs WHERE id=?", (job_id,))
            try:
                current = json.loads(row["result_json"]) if row and row["result_json"] else {}
            except json.JSONDecodeError:
                current = {}
            partial = current.get("projects") or []
            partial.append(entry)
            current["projects"] = partial
            current["partial"] = True
            conn.execute(
                "UPDATE jobs SET result_json=? WHERE id=?",
                (json.dumps(current), job_id),
            )


def _exec_sizing_single(
    settings: Settings, job, progress: _Progress,
    budget: Optional[WorkerBudget] = None,
) -> tuple[str, str]:
    from .. import api

    out_dir = settings.runs_dir / str(job["id"])
    out_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = _materialize_job_yaml(settings, job, out_dir)
    params = _tuplify(json.loads(job["params_json"]))
    site_standing = standing_from_params(params)
    params.pop("standing", None)
    load = api.load_profile(_load_file_for(job), nmi=job["nmi"])
    progress("load", f"{float(load.sum())/1000.0:,.1f} MWh over {load.index[0].date()} → {load.index[-1].date()}")
    reservation = (
        budget.reserve(settings.sweep_workers) if budget is not None else nullcontext()
    )
    with reservation:
        summary = api.run_sizing_sweep(
            load,
            yaml_path=yaml_path,
            output_dir=out_dir,
            load_path=_load_file_for(job),
            workers=settings.sweep_workers,
            site_standing=site_standing,
            progress=progress,
            **params,
        )
    result = {
        "n_configs": summary.n_configs,
        "project_life_years": summary.project_life_years,
        "best": asdict(summary.best),
        "export_paths": {k: Path(v).name for k, v in summary.export_paths.items()},
    }
    return str(out_dir), json.dumps(result)


def _exec_sizing_batch(
    settings: Settings, job, progress: _Progress,
    budget: Optional[WorkerBudget] = None,
) -> tuple[str, str]:
    from ..batch import BatchProject, run_batch

    params = _tuplify(json.loads(job["params_json"]))
    params.pop("standing", None)  # batch standing data is per-site (manifest)
    batch_root = settings.batches_dir / str(job["id"])
    batch_root.mkdir(parents=True, exist_ok=True)
    yaml_path = _materialize_job_yaml(settings, job, batch_root)

    manifest = _read_manifest(Path(job["input_dir"]))
    projects = None
    if manifest is not None:
        projects = [
            BatchProject(name=name, load_path=load_path, nmi=nmi, standing=standing)
            for name, load_path, nmi, standing in _manifest_projects(manifest)
        ]

    partial_lock = threading.Lock()

    def _on_project_done(res) -> None:
        _append_partial_project(
            settings, job["id"],
            {
                "name": res.name,
                "success": res.success,
                "best_npv_aud": res.best_npv_aud,
                "best_solar_kw": res.best_solar_kw,
                "best_bess_kwh": res.best_bess_kwh,
                "tariff": res.tariff,
                "error": res.error,
            },
            partial_lock,
        )

    result = run_batch(
        batch_inputs=None if projects is not None else Path(job["input_dir"]),
        projects=projects,
        batch_outputs=batch_root,
        batch_name=job["name"],
        yaml_path=yaml_path,
        workers=settings.sweep_workers,
        site_workers=settings.effective_batch_site_workers(),
        worker_budget=budget,
        on_project_done=_on_project_done,
        progress=progress,
        **params,
    )
    index_path = result.batch_dir / "batch_index.json"
    result_json = index_path.read_text(encoding="utf-8") if index_path.exists() else "{}"
    return str(result.batch_dir), result_json


def _exec_tariff(
    settings: Settings, job, progress: _Progress,
    budget: Optional[WorkerBudget] = None,
) -> tuple[str, str]:
    """Tariff selection — single file or batch of projects. Fast (seconds each)."""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from .. import api
    from ..batch import _discover_projects
    from ..cost_stack.tariff_selection import select_cheapest_tariff
    from ..io.tariff_export import export_tariff_bundle, export_tariff_batch_summary
    from ..utils.intervals import fy_end_for

    params = json.loads(job["params_json"])
    out_dir = settings.tariff_dir / str(job["id"])
    out_dir.mkdir(parents=True, exist_ok=True)

    default_site = SiteStandingData(
        tni=params.get("tni") or "WMUR",
        distance_to_substation_km=float(params.get("distance_km") or 0.0),
        voltage=params.get("voltage", "LV"),
        cmd_kVA=params.get("cmd_kva") or None,
        assumed_power_factor=float(params.get("power_factor") or 0.9),
    )
    select_kwargs = dict(
        exclude_demand_tariffs=bool(params.get("exclude_demand_tariffs")),
        include_rt5_rt6=bool(params.get("include_rt5_rt6", True)),
    )
    fy_override = params.get("fy_end") or None

    def _run_one(load_path: Path, nmi: Optional[str], dest: Path,
                 site: SiteStandingData) -> dict:
        load = api.load_profile(load_path, nmi=nmi)
        fy = int(fy_override) if fy_override else fy_end_for(load.index[-1])
        result = select_cheapest_tariff(load, site, fy_end=fy, **select_kwargs)
        export_tariff_bundle(dest, result, site=site, load=load)
        return asdict(result)

    if job["kind"] == "single":
        progress("select", "Selecting cheapest eligible tariff…")
        result_dict = _run_one(_load_file_for(job), job["nmi"], out_dir, default_site)
        progress("done", f"Chosen tariff: {result_dict['chosen'] or '(none priced)'}")
        return str(out_dir), json.dumps(result_dict)

    # Batch: manifest (per-site standing data) or legacy dir-of-projects.
    manifest = _read_manifest(Path(job["input_dir"]))
    if manifest is not None:
        entries = [
            (name, load_path, nmi, standing or default_site)
            for name, load_path, nmi, standing in _manifest_projects(manifest)
        ]
    else:
        entries = [
            (name, load_path, None, default_site)
            for name, load_path in _discover_projects(Path(job["input_dir"]))
        ]

    total = len(entries)
    done_lock = threading.Lock()
    done_count = 0
    rows: list[Optional[dict]] = [None] * total

    def _run_project(i: int) -> None:
        nonlocal done_count
        name, load_path, nmi, site = entries[i]
        dest = out_dir / name
        dest.mkdir(exist_ok=True)
        try:
            result_dict = _run_one(load_path, nmi, dest, site)
            rows[i] = {"project": name, "ok": True, **result_dict}
        except RunCancelled:
            raise
        except Exception as exc:  # keep going, mirror run_batch error isolation
            (out_dir / f"{name}.error.txt").write_text(
                f"{type(exc).__name__}: {exc}", encoding="utf-8"
            )
            rows[i] = {"project": name, "ok": False, "error": str(exc)}
        with done_lock:
            done_count += 1
            d = done_count
        progress("site_done", f"[{d}/{total}] {name}")

    workers = min(4, max(1, total))
    if workers <= 1:
        for i in range(total):
            _run_project(i)
    else:
        with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="tariff") as pool:
            futures = {pool.submit(_run_project, i): i for i in range(total)}
            try:
                for fut in as_completed(futures):
                    fut.result()
            except RunCancelled:
                for f in futures:
                    f.cancel()
                raise
    progress("summary", "Writing batch tariff summary…")
    final_rows = [r for r in rows if r is not None]
    export_tariff_batch_summary(out_dir, final_rows)
    return str(out_dir), json.dumps({"projects": final_rows})


_EXECUTORS = {
    ("sizing", "single"): _exec_sizing_single,
    ("sizing", "batch"): _exec_sizing_batch,
    ("tariff", "single"): _exec_tariff,
    ("tariff", "batch"): _exec_tariff,
}


def execute_job(
    settings: Settings, job_id: int, budget: Optional[WorkerBudget] = None
) -> None:
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    if job is None:
        return
    out_root = (
        settings.runs_dir if (job["function"], job["kind"]) == ("sizing", "single")
        else settings.batches_dir if job["function"] == "sizing"
        else settings.tariff_dir
    )
    log_dir = out_root / str(job_id)
    log_dir.mkdir(parents=True, exist_ok=True)
    progress = _Progress(settings, job_id, log_dir / "job.log", kind=job["kind"])
    try:
        executor = _EXECUTORS[(job["function"], job["kind"])]
        output_dir, result_json = executor(settings, job, progress, budget)
        with connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status='succeeded', finished_at=?, output_dir=?, "
                "result_json=?, progress_pct=100 WHERE id=?",
                (_now(), output_dir, result_json, job_id),
            )
    except RunCancelled:
        with connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status='cancelled', finished_at=?, output_dir=? WHERE id=?",
                (_now(), str(log_dir), job_id),
            )
    except Exception as exc:
        err = f"{type(exc).__name__}: {exc}"
        try:
            with (log_dir / "job.log").open("a", encoding="utf-8") as fh:
                fh.write(f"[{_now()}] FAILED\n{traceback.format_exc()}\n")
        except OSError:
            pass
        with connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status='failed', finished_at=?, error=?, output_dir=? "
                "WHERE id=?",
                (_now(), err, str(log_dir), job_id),
            )


# ---------------------------------------------------------------------------
# Worker pool & housekeeping
# ---------------------------------------------------------------------------


def recover_orphans(settings: Settings) -> None:
    with connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE jobs SET status='failed', error='orphaned by app restart', "
            "finished_at=? WHERE status='running'",
            (_now(),),
        )


def prune_batch_inputs(settings: Settings, *, upload_ttl_hours: float = 24.0) -> int:
    """Remove orphaned job-input dirs; returns the number removed.

    - ``batch_inputs/<uuid>/`` manifest dirs not referenced by any job's
      ``input_dir`` (their job was deleted, or the run form was abandoned).
    - ``uploads/<uuid>/`` staging dirs older than ``upload_ttl_hours`` that
      no job references — site creation consumes its own staging dir, but
      abandoned uploads would otherwise accumulate forever.
    """
    with connect(settings.db_path) as conn:
        rows = query_all(conn, "SELECT input_dir FROM jobs WHERE input_dir IS NOT NULL")
    live = {str(Path(r["input_dir"]).resolve()) for r in rows}
    removed = 0
    if settings.batch_inputs_dir.is_dir():
        for d in settings.batch_inputs_dir.iterdir():
            if d.is_dir() and str(d.resolve()) not in live:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    cutoff = time.time() - upload_ttl_hours * 3600.0
    if settings.uploads_dir.is_dir():
        for d in settings.uploads_dir.iterdir():
            try:
                stale = d.stat().st_mtime < cutoff
            except OSError:
                continue
            if d.is_dir() and stale and str(d.resolve()) not in live:
                shutil.rmtree(d, ignore_errors=True)
                removed += 1
    return removed


def _claim_next(settings: Settings) -> Optional[int]:
    with connect(settings.db_path) as conn:
        row = query_one(
            conn, "SELECT id FROM jobs WHERE status='queued' ORDER BY id LIMIT 1"
        )
        if row is None:
            return None
        cur = conn.execute(
            "UPDATE jobs SET status='running', started_at=? WHERE id=? AND status='queued'",
            (_now(), row["id"]),
        )
        return row["id"] if cur.rowcount else None


def worker_loop(
    settings: Settings, stop: threading.Event,
    budget: Optional[WorkerBudget] = None,
) -> None:
    while not stop.is_set():
        job_id = _claim_next(settings)
        if job_id is None:
            stop.wait(1.0)
            continue
        execute_job(settings, job_id, budget)


def start_workers(settings: Settings) -> tuple[list[threading.Thread], threading.Event]:
    """Start the job-worker pool sharing one process-wide sweep budget."""
    stop = threading.Event()
    budget = WorkerBudget(settings.worker_budget)
    threads = []
    for i in range(max(1, settings.max_concurrent_jobs)):
        thread = threading.Thread(
            target=worker_loop, args=(settings, stop, budget),
            daemon=True, name=f"job-worker-{i}",
        )
        thread.start()
        threads.append(thread)
    return threads, stop
