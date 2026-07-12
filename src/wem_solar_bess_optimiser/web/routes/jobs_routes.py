"""Job list, detail, progress polling, cancel/re-run, file serving, ZIP export."""

from __future__ import annotations

import json
import mimetypes
import sqlite3
from pathlib import Path

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.responses import FileResponse, RedirectResponse
from starlette.background import BackgroundTask

from ..auth import get_settings, require_user
from ..config import Settings
from ..db import connect, query_all, query_one
from ..ziputil import zip_directory
from . import render

router = APIRouter()

ACTIVE_STATUSES = ("queued", "running")


def _get_job(settings: Settings, job_id: int, user: sqlite3.Row) -> sqlite3.Row:
    with connect(settings.db_path) as conn:
        job = query_one(
            conn,
            "SELECT j.*, u.username, s.name AS site_name, b.name AS batch_name "
            "FROM jobs j JOIN users u ON u.id = j.user_id "
            "LEFT JOIN sites s ON s.id = j.site_id "
            "LEFT JOIN batches b ON b.id = j.batch_id "
            "WHERE j.id = ?",
            (job_id,),
        )
    if job is None:
        raise HTTPException(404, "No such job")
    if user["role"] != "admin" and job["user_id"] != user["id"]:
        raise HTTPException(403, "Not your job")
    return job


def _result(job: sqlite3.Row) -> dict:
    try:
        return json.loads(job["result_json"]) if job["result_json"] else {}
    except json.JSONDecodeError:
        return {}


@router.get("/jobs")
def list_jobs(
    request: Request,
    function: str = "",
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    clauses, params = [], []
    if user["role"] != "admin":
        clauses.append("j.user_id = ?")
        params.append(user["id"])
    if function in ("sizing", "tariff"):
        clauses.append("j.function = ?")
        params.append(function)
    where = f"WHERE {' AND '.join(clauses)}" if clauses else ""
    with connect(settings.db_path) as conn:
        jobs = query_all(
            conn,
            f"SELECT j.*, u.username, s.name AS site_name, b.name AS batch_name "
            f"FROM jobs j JOIN users u ON u.id = j.user_id "
            f"LEFT JOIN sites s ON s.id = j.site_id "
            f"LEFT JOIN batches b ON b.id = j.batch_id "
            f"{where} ORDER BY j.id DESC LIMIT 200",
            tuple(params),
        )
    return render(request, "jobs_list.html", user=user, jobs=jobs, function=function)


@router.get("/jobs/{job_id}")
def job_detail(
    request: Request,
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    result = _result(job)
    projects = []
    if job["kind"] == "batch" and result:
        for p in result.get("projects", []):
            dirname = (
                Path(p["output_dir"]).name if p.get("output_dir") else p.get("project", "")
            )
            projects.append({**p, "dirname": dirname})
    return render(
        request, "job_detail.html", user=user, job=job,
        result=result, projects=projects,
        params=json.loads(job["params_json"]),
        is_active=job["status"] in ACTIVE_STATUSES,
    )


@router.get("/jobs/{job_id}/progress")
def job_progress(
    request: Request,
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    response = render(
        request, "partials/job_progress.html", user=user, job=job,
        result=_result(job),
        is_active=job["status"] in ACTIVE_STATUSES,
    )
    if job["status"] not in ACTIVE_STATUSES and request.headers.get("hx-request"):
        # Job finished since the page loaded — reload to swap in the results view.
        response.headers["HX-Refresh"] = "true"
    return response


@router.post("/jobs/{job_id}/cancel")
def cancel_job(
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    if job["status"] in ACTIVE_STATUSES:
        with connect(settings.db_path) as conn:
            # Queued jobs cancel instantly; running ones cooperatively.
            conn.execute(
                "UPDATE jobs SET cancel_requested = 1, "
                "status = CASE WHEN status='queued' THEN 'cancelled' ELSE status END, "
                "finished_at = CASE WHEN status='queued' THEN datetime('now') "
                "ELSE finished_at END WHERE id = ?",
                (job_id,),
            )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/{job_id}/rerun")
def rerun_job(
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    if not Path(job["input_dir"]).is_dir():
        raise HTTPException(409, "Original input files no longer exist")
    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir, "
            "nmi, assumptions_version_id, overrides_yaml, site_id, batch_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                job["function"], job["kind"], user["id"], f"{job['name']} (re-run)",
                job["params_json"], job["input_dir"], job["nmi"],
                job["assumptions_version_id"], job["overrides_yaml"],
                job["site_id"], job["batch_id"],
            ),
        )
        new_id = cur.lastrowid
    return RedirectResponse(f"/jobs/{new_id}", status_code=303)


@router.get("/jobs/{job_id}/assumptions")
def job_assumptions(
    request: Request,
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    sections: dict[str, dict] = {}
    if job["output_dir"]:
        out = Path(job["output_dir"])
        source = out / ("selection.json" if job["function"] == "tariff" else "assumptions.json")
        if source.exists():
            try:
                data = json.loads(source.read_text(encoding="utf-8"))
                sections = {
                    k: v for k, v in data.items() if isinstance(v, dict)
                } or {"assumptions": data}
            except (json.JSONDecodeError, OSError):
                sections = {}
    return render(
        request, "job_assumptions.html", user=user, job=job,
        sections=sections, params=json.loads(job["params_json"]),
    )


@router.get("/jobs/{job_id}/files/{file_path:path}")
def serve_job_file(
    job_id: int,
    file_path: str,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    if not job["output_dir"]:
        raise HTTPException(404, "No output yet")
    root = Path(job["output_dir"]).resolve()
    target = (root / file_path).resolve()
    if not target.is_relative_to(root):
        raise HTTPException(403, "Path escapes output directory")
    if not target.is_file():
        raise HTTPException(404, "No such file")
    media_type = mimetypes.guess_type(target.name)[0] or "application/octet-stream"
    return FileResponse(target, media_type=media_type)


@router.get("/jobs/{job_id}/download.zip")
def download_job_zip(
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    if not job["output_dir"]:
        raise HTTPException(404, "No output yet")
    arc = f"{job['function']}-{job_id}"
    zip_path = zip_directory(settings, Path(job["output_dir"]), arc)
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"{arc}.zip",
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )


@router.get("/jobs/{job_id}/projects/{project}/download.zip")
def download_project_zip(
    job_id: int,
    project: str,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    """One project bundle out of a batch job's output."""
    job = _get_job(settings, job_id, user)
    if not job["output_dir"] or job["kind"] != "batch":
        raise HTTPException(404, "Not a batch job with output")
    root = Path(job["output_dir"]).resolve()
    target = (root / project).resolve()
    if not target.is_relative_to(root) or not target.is_dir():
        raise HTTPException(404, "No such project")
    zip_path = zip_directory(settings, target, project)
    return FileResponse(
        zip_path,
        media_type="application/zip",
        filename=f"{project}.zip",
        background=BackgroundTask(zip_path.unlink, missing_ok=True),
    )


@router.get("/jobs/{job_id}/log")
def job_log(
    job_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    job = _get_job(settings, job_id, user)
    if not job["output_dir"]:
        return Response("(no log yet)", media_type="text/plain")
    log_path = Path(job["output_dir"]) / "job.log"
    if not log_path.exists():
        # Batch jobs move output_dir to the timestamped batch dir; the log
        # stays at the job root one level up.
        alt = Path(job["output_dir"]).parent / "job.log"
        log_path = alt if alt.exists() else log_path
    text = log_path.read_text(encoding="utf-8") if log_path.exists() else "(no log yet)"
    return Response(text, media_type="text/plain; charset=utf-8")
