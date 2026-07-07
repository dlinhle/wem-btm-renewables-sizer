"""New-run forms, upload previews, and job creation for both functions."""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, Form, Request, UploadFile
from fastapi.responses import RedirectResponse

from .. import assumptions as assumptions_svc
from .. import uploads as uploads_svc
from ..auth import get_settings, require_user
from ..config import Settings
from ..db import connect, query_all
from ..uploads import UploadError
from . import render

router = APIRouter()

MAX_UPLOAD_BYTES = 200 * 1024 * 1024


# ---------------------------------------------------------------------------
# Home
# ---------------------------------------------------------------------------


@router.get("/")
def home(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    where = "" if user["role"] == "admin" else "WHERE user_id = ?"
    params = () if user["role"] == "admin" else (user["id"],)
    with connect(settings.db_path) as conn:
        recent = query_all(
            conn,
            f"SELECT j.*, u.username FROM jobs j JOIN users u ON u.id = j.user_id "
            f"{where.replace('user_id', 'j.user_id')} ORDER BY j.id DESC LIMIT 8",
            params,
        )
    return render(request, "home.html", user=user, recent=recent)


# ---------------------------------------------------------------------------
# Upload previews (HTMX partials, shared by both functions)
# ---------------------------------------------------------------------------


@router.post("/upload/single")
async def upload_single(
    request: Request,
    file: UploadFile,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, error="File too large (200 MB max)")
    try:
        upload_id, _path = uploads_svc.save_upload(settings, file.filename or "load.csv", content)
        preview = uploads_svc.preview_load(settings, upload_id)
    except UploadError as exc:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, error=str(exc))
    return render(request, "partials/upload_result.html", user=user,
                  preview=preview, error=preview.error)


@router.post("/upload/single/nmi")
def upload_single_nmi(
    request: Request,
    upload_id: str = Form(...),
    nmi: str = Form(...),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    """Re-preview after the user switches NMI."""
    try:
        preview = uploads_svc.preview_load(settings, upload_id, nmi=nmi or None)
    except UploadError as exc:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, error=str(exc))
    return render(request, "partials/upload_result.html", user=user,
                  preview=preview, error=preview.error)


@router.post("/upload/batch")
async def upload_batch(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    form = await request.form()
    files: list[tuple[str, bytes]] = []
    total = 0
    for f in form.getlist("files"):
        if not isinstance(f, UploadFile) or not f.filename:
            continue
        content = await f.read()
        total += len(content)
        if total > MAX_UPLOAD_BYTES:
            return render(request, "partials/batch_upload_result.html", user=user,
                          upload_id=None, projects=[], error="Upload too large (200 MB max)")
        files.append((f.filename, content))
    try:
        upload_id, _root = uploads_svc.save_batch_upload(settings, files)
        projects = uploads_svc.batch_projects(settings, upload_id)
    except UploadError as exc:
        return render(request, "partials/batch_upload_result.html", user=user,
                      upload_id=None, projects=[], error=str(exc))
    return render(
        request, "partials/batch_upload_result.html", user=user,
        upload_id=upload_id,
        projects=[(name, path.name) for name, path in projects],
        error=None,
    )


# ---------------------------------------------------------------------------
# New-run forms
# ---------------------------------------------------------------------------


@router.get("/new/sizing")
def new_sizing(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    return render(
        request, "run_new.html", user=user,
        active_version=active,
        active_yaml=active["yaml_text"] if active else "",
    )


@router.get("/new/sizing-batch")
def new_sizing_batch(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    return render(
        request, "batch_new.html", user=user,
        active_version=active,
        active_yaml=active["yaml_text"] if active else "",
    )


@router.get("/new/tariff")
def new_tariff(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
):
    return render(request, "tariff_new.html", user=user)


# ---------------------------------------------------------------------------
# Job creation
# ---------------------------------------------------------------------------


def _insert_job(
    settings: Settings,
    *,
    function: str,
    kind: str,
    user_id: int,
    name: str,
    params: dict,
    input_dir: str,
    nmi: Optional[str],
    assumptions_version_id: Optional[int],
    overrides_yaml: Optional[str],
) -> int:
    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir, "
            "nmi, assumptions_version_id, overrides_yaml) VALUES (?,?,?,?,?,?,?,?,?)",
            (
                function, kind, user_id, name, json.dumps(params), input_dir,
                nmi, assumptions_version_id, overrides_yaml,
            ),
        )
        return cur.lastrowid


def _opt_float(v: str) -> Optional[float]:
    v = (v or "").strip()
    return float(v) if v else None


def _resolve_overrides(
    settings: Settings, overrides_yaml: str
) -> tuple[Optional[int], Optional[str], Optional[str]]:
    """Return (pinned_version_id, overrides_or_none, error)."""
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    version_id = active["id"] if active else None
    text = (overrides_yaml or "").strip()
    if not text or (active and text == active["yaml_text"].strip()):
        return version_id, None, None
    check = assumptions_svc.validate_yaml(text)
    if not check.ok:
        return version_id, None, f"Assumption override YAML invalid: {check.error}"
    return version_id, text, None


@router.post("/jobs/sizing/single")
def create_sizing_single(
    request: Request,
    upload_id: str = Form(...),
    nmi: str = Form(""),
    name: str = Form(""),
    solar_min: float = Form(0.0), solar_max: float = Form(500.0), solar_step: float = Form(50.0),
    bess_min: float = Form(0.0), bess_max: float = Form(500.0), bess_step: float = Form(50.0),
    dispatch: str = Form("lp"),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    project_life_years: int = Form(20),
    tariff: str = Form(""),
    solar_azimuth_deg: int = Form(0),
    auto_range: bool = Form(False),
    coarse_refine: bool = Form(False),
    per_cell_tariff: bool = Form(True),
    exclude_demand_tariffs: bool = Form(False),
    include_rt5_rt6: bool = Form(True),
    grid_import_cost_multiplier: float = Form(1.0),
    capex_bess_per_kwh: str = Form(""),
    stc_install: str = Form(""),
    overrides_yaml: str = Form(""),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    try:
        upload_dir = uploads_svc.resolve_upload(settings, upload_id)
    except UploadError as exc:
        return render(request, "run_new.html", user=user, error=str(exc),
                      active_version=None, active_yaml="")
    if dispatch not in ("rule", "lp") or voltage not in ("LV", "HV"):
        return render(request, "run_new.html", user=user, error="Bad dispatch/voltage",
                      active_version=None, active_yaml="")
    params: dict = {
        "solar_kw_range": [solar_min, solar_max, solar_step],
        "bess_kwh_range": [bess_min, bess_max, bess_step],
        "sizing_dispatch": dispatch,
        "voltage": voltage,
        "power_factor": power_factor,
        "project_life_years": project_life_years,
        "solar_azimuth_deg": solar_azimuth_deg,
        "auto_range": auto_range,
        "coarse_refine": coarse_refine,
        "per_cell_tariff": per_cell_tariff,
        "exclude_demand_tariffs": exclude_demand_tariffs,
        "include_rt5_rt6": include_rt5_rt6,
        "grid_import_cost_multiplier": grid_import_cost_multiplier,
    }
    if tariff.strip():
        params["tariff"] = tariff.strip()
    capex = _opt_float(capex_bess_per_kwh)
    if capex is not None:
        params["capex_bess_per_kwh"] = capex
    if stc_install.strip():
        try:
            y, m = stc_install.strip().split("-")
            params["stc_install_year"], params["stc_install_month"] = int(y), int(m)
        except ValueError:
            return render(request, "run_new.html", user=user,
                          error="STC install date must be YYYY-MM",
                          active_version=None, active_yaml="")
    version_id, overrides, err = _resolve_overrides(settings, overrides_yaml)
    if err:
        return render(request, "run_new.html", user=user, error=err,
                      active_version=None, active_yaml=overrides_yaml)
    job_id = _insert_job(
        settings, function="sizing", kind="single", user_id=user["id"],
        name=name.strip() or f"sizing run",
        params=params, input_dir=str(upload_dir), nmi=nmi.strip() or None,
        assumptions_version_id=version_id, overrides_yaml=overrides,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/sizing/batch")
def create_sizing_batch(
    request: Request,
    upload_id: str = Form(...),
    name: str = Form(""),
    solar_min: float = Form(0.0), solar_max: float = Form(500.0), solar_step: float = Form(50.0),
    bess_min: float = Form(0.0), bess_max: float = Form(500.0), bess_step: float = Form(50.0),
    dispatch: str = Form("lp"),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    project_life_years: int = Form(20),
    auto_range: bool = Form(True),
    coarse_refine: bool = Form(False),
    per_cell_tariff: bool = Form(True),
    exclude_demand_tariffs: bool = Form(False),
    include_rt5_rt6: bool = Form(True),
    grid_import_cost_multiplier: float = Form(1.0),
    capex_bess_per_kwh: str = Form(""),
    stc_install: str = Form(""),
    overrides_yaml: str = Form(""),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    try:
        upload_dir = uploads_svc.resolve_upload(settings, upload_id)
    except UploadError as exc:
        return render(request, "batch_new.html", user=user, error=str(exc))
    if dispatch not in ("rule", "lp") or voltage not in ("LV", "HV"):
        return render(request, "batch_new.html", user=user, error="Bad dispatch/voltage")
    params: dict = {
        "solar_kw_range": [solar_min, solar_max, solar_step],
        "bess_kwh_range": [bess_min, bess_max, bess_step],
        "dispatch": dispatch,
        "voltage": voltage,
        "power_factor": power_factor,
        "project_life_years": project_life_years,
        "auto_range": auto_range,
        "coarse_refine": coarse_refine,
        "per_cell_tariff": per_cell_tariff,
        "exclude_demand_tariffs": exclude_demand_tariffs,
        "include_rt5_rt6": include_rt5_rt6,
        "grid_import_cost_multiplier": grid_import_cost_multiplier,
    }
    capex = _opt_float(capex_bess_per_kwh)
    if capex is not None:
        params["capex_bess_per_kwh"] = capex
    if stc_install.strip():
        try:
            y, m = stc_install.strip().split("-")
            params["stc_install_year"], params["stc_install_month"] = int(y), int(m)
        except ValueError:
            return render(request, "batch_new.html", user=user,
                          error="STC install date must be YYYY-MM")
    version_id, overrides, err = _resolve_overrides(settings, overrides_yaml)
    if err:
        return render(request, "batch_new.html", user=user, error=err)
    job_id = _insert_job(
        settings, function="sizing", kind="batch", user_id=user["id"],
        name=name.strip() or "sizing batch",
        params=params, input_dir=str(upload_dir), nmi=None,
        assumptions_version_id=version_id, overrides_yaml=overrides,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.post("/jobs/tariff/{kind}")
def create_tariff_job(
    request: Request,
    kind: str,
    upload_id: str = Form(...),
    nmi: str = Form(""),
    name: str = Form(""),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    tni: str = Form("WMUR"),
    distance_km: float = Form(0.0),
    cmd_kva: str = Form(""),
    fy_end: str = Form(""),
    include_rt5_rt6: bool = Form(True),
    exclude_demand_tariffs: bool = Form(False),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    if kind not in ("single", "batch"):
        return RedirectResponse("/new/tariff", status_code=303)
    try:
        upload_dir = uploads_svc.resolve_upload(settings, upload_id)
    except UploadError as exc:
        return render(request, "tariff_new.html", user=user, error=str(exc))
    if voltage not in ("LV", "HV"):
        return render(request, "tariff_new.html", user=user, error="Bad voltage")
    if not (0 < power_factor <= 1):
        return render(request, "tariff_new.html", user=user,
                      error="Power factor must be in (0, 1]")
    params = {
        "voltage": voltage,
        "power_factor": power_factor,
        "tni": tni.strip() or "WMUR",
        "distance_km": distance_km,
        "cmd_kva": _opt_float(cmd_kva),
        "fy_end": int(fy_end) if fy_end.strip() else None,
        "include_rt5_rt6": include_rt5_rt6,
        "exclude_demand_tariffs": exclude_demand_tariffs,
    }
    job_id = _insert_job(
        settings, function="tariff", kind=kind, user_id=user["id"],
        name=name.strip() or "tariff selection",
        params=params, input_dir=str(upload_dir), nmi=nmi.strip() or None,
        assumptions_version_id=None, overrides_yaml=None,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)
