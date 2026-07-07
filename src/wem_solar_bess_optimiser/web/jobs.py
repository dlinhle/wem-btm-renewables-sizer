"""Background job worker: claims queued jobs from SQLite and runs them.

One daemon thread executes jobs serially — a sizing sweep already
parallelises internally via worker processes, so queueing at the job level
keeps memory bounded and the box responsive.
"""

from __future__ import annotations

import datetime as _dt
import json
import re
import threading
import time
import traceback
from dataclasses import asdict
from pathlib import Path
from typing import Optional

from .config import Settings
from .db import connect, query_one

_CELLS_RE = re.compile(r"(\d+)/(\d+) cells \((\d+)%\)")
_PROJECT_RE = re.compile(r"\[(\d+)/(\d+)\]")

# Range kwargs arrive from params_json as lists; the API wants tuples.
_RANGE_KEYS = {"solar_kw_range", "bess_kwh_range"}


class JobCancelled(Exception):
    pass


def _now() -> str:
    return _dt.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class _Progress:
    """Progress callback: appends to job.log, updates the jobs row, checks cancel."""

    def __init__(self, settings: Settings, job_id: int, log_path: Path):
        self.settings = settings
        self.job_id = job_id
        self.log_path = log_path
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

    def __call__(self, stage: str, msg: str) -> None:
        with self.log_path.open("a", encoding="utf-8") as fh:
            fh.write(f"[{_now()}] {stage}: {msg}\n")
        pct: Optional[float] = None
        m = _CELLS_RE.search(msg)
        if m:
            pct = float(m.group(3))
        elif stage == "project":
            m = _PROJECT_RE.search(msg)
            if m:
                done, total = int(m.group(1)), int(m.group(2))
                pct = 100.0 * (done - 1) / total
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


def _exec_sizing_single(settings: Settings, job, progress: _Progress) -> tuple[str, str]:
    from .. import api

    out_dir = settings.runs_dir / str(job["id"])
    out_dir.mkdir(parents=True, exist_ok=True)
    yaml_path = _materialize_job_yaml(settings, job, out_dir)
    params = _tuplify(json.loads(job["params_json"]))
    load = api.load_profile(_load_file_for(job), nmi=job["nmi"])
    progress("load", f"{float(load.sum())/1000.0:,.1f} MWh over {load.index[0].date()} → {load.index[-1].date()}")
    summary = api.run_sizing_sweep(
        load,
        yaml_path=yaml_path,
        output_dir=out_dir,
        load_path=_load_file_for(job),
        workers=settings.sweep_workers,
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


def _exec_sizing_batch(settings: Settings, job, progress: _Progress) -> tuple[str, str]:
    from ..batch import run_batch

    params = _tuplify(json.loads(job["params_json"]))
    batch_root = settings.batches_dir / str(job["id"])
    batch_root.mkdir(parents=True, exist_ok=True)
    yaml_path = _materialize_job_yaml(settings, job, batch_root)
    result = run_batch(
        batch_inputs=Path(job["input_dir"]),
        batch_outputs=batch_root,
        batch_name=job["name"],
        yaml_path=yaml_path,
        workers=settings.sweep_workers,
        progress=progress,
        **params,
    )
    index_path = result.batch_dir / "batch_index.json"
    result_json = index_path.read_text(encoding="utf-8") if index_path.exists() else "{}"
    return str(result.batch_dir), result_json


def _exec_tariff(settings: Settings, job, progress: _Progress) -> tuple[str, str]:
    """Tariff selection — single file or batch of projects. Fast (seconds each)."""
    from .. import api
    from ..batch import _discover_projects
    from ..cost_stack.tariff_selection import select_cheapest_tariff
    from ..domain.types import SiteStandingData
    from ..io.tariff_export import export_tariff_bundle, export_tariff_batch_summary
    from ..utils.intervals import fy_end_for

    params = json.loads(job["params_json"])
    out_dir = settings.tariff_dir / str(job["id"])
    out_dir.mkdir(parents=True, exist_ok=True)

    site = SiteStandingData(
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

    def _run_one(load_path: Path, nmi: Optional[str], dest: Path) -> dict:
        load = api.load_profile(load_path, nmi=nmi)
        fy = int(fy_override) if fy_override else fy_end_for(load.index[-1])
        result = select_cheapest_tariff(load, site, fy_end=fy, **select_kwargs)
        export_tariff_bundle(dest, result, site=site, load=load)
        return asdict(result)

    if job["kind"] == "single":
        progress("select", "Selecting cheapest eligible tariff…")
        result_dict = _run_one(_load_file_for(job), job["nmi"], out_dir)
        progress("done", f"Chosen tariff: {result_dict['chosen'] or '(none priced)'}")
        return str(out_dir), json.dumps(result_dict)

    projects = _discover_projects(Path(job["input_dir"]))
    rows = []
    for i, (name, load_path) in enumerate(projects, start=1):
        progress("project", f"[{i}/{len(projects)}] {name} — {load_path.name}")
        dest = out_dir / name
        dest.mkdir(exist_ok=True)
        try:
            result_dict = _run_one(load_path, None, dest)
            rows.append({"project": name, "ok": True, **result_dict})
        except Exception as exc:  # keep going, mirror run_batch error isolation
            (out_dir / f"{name}.error.txt").write_text(
                f"{type(exc).__name__}: {exc}", encoding="utf-8"
            )
            rows.append({"project": name, "ok": False, "error": str(exc)})
    progress("summary", "Writing batch tariff summary…")
    export_tariff_batch_summary(out_dir, rows)
    return str(out_dir), json.dumps({"projects": rows})


_EXECUTORS = {
    ("sizing", "single"): _exec_sizing_single,
    ("sizing", "batch"): _exec_sizing_batch,
    ("tariff", "single"): _exec_tariff,
    ("tariff", "batch"): _exec_tariff,
}


def execute_job(settings: Settings, job_id: int) -> None:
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
    progress = _Progress(settings, job_id, log_dir / "job.log")
    try:
        executor = _EXECUTORS[(job["function"], job["kind"])]
        output_dir, result_json = executor(settings, job, progress)
        with connect(settings.db_path) as conn:
            conn.execute(
                "UPDATE jobs SET status='succeeded', finished_at=?, output_dir=?, "
                "result_json=?, progress_pct=100 WHERE id=?",
                (_now(), output_dir, result_json, job_id),
            )
    except JobCancelled:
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
# Worker thread
# ---------------------------------------------------------------------------


def recover_orphans(settings: Settings) -> None:
    with connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE jobs SET status='failed', error='orphaned by app restart', "
            "finished_at=? WHERE status='running'",
            (_now(),),
        )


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


def worker_loop(settings: Settings, stop: threading.Event) -> None:
    while not stop.is_set():
        job_id = _claim_next(settings)
        if job_id is None:
            stop.wait(1.0)
            continue
        execute_job(settings, job_id)


def start_worker(settings: Settings) -> tuple[threading.Thread, threading.Event]:
    stop = threading.Event()
    thread = threading.Thread(
        target=worker_loop, args=(settings, stop), daemon=True, name="job-worker"
    )
    thread.start()
    return thread, stop
