"""Dashboard, upload previews, shared job-creation helpers, legacy redirects.

Runs are launched from Sites and Batches (see sites_routes / batches_routes);
this module keeps the pieces they share: the HTMX upload previews, the
params_json builders, and ``insert_job``. The old function-first pages
(``/new/*``) 301-redirect into the site-first flow.
"""

from __future__ import annotations

import json
import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, Request, UploadFile
from fastapi.responses import RedirectResponse
from starlette.datastructures import UploadFile as StarletteUploadFile

from .. import uploads as uploads_svc
from ..auth import get_settings, require_user
from ..config import Settings
from ..db import connect, query_all, query_one
from ..uploads import UploadError
from . import render

router = APIRouter()

MAX_UPLOAD_BYTES = 200 * 1024 * 1024


# ---------------------------------------------------------------------------
# Dashboard
# ---------------------------------------------------------------------------


@router.get("/")
def home(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    admin = user["role"] == "admin"
    scope = "" if admin else " WHERE user_id = ?"
    args = () if admin else (user["id"],)
    with connect(settings.db_path) as conn:
        counts = {
            "sites": query_one(conn, f"SELECT COUNT(*) AS c FROM sites{scope}", args)["c"],
            "batches": query_one(conn, f"SELECT COUNT(*) AS c FROM batches{scope}", args)["c"],
            "runs": query_one(conn, f"SELECT COUNT(*) AS c FROM jobs{scope}", args)["c"],
            "active": query_one(
                conn,
                f"SELECT COUNT(*) AS c FROM jobs WHERE status IN ('queued','running')"
                + ("" if admin else " AND user_id = ?"),
                args,
            )["c"],
        }
        recent = query_all(
            conn,
            "SELECT j.*, u.username, s.name AS site_name, b.name AS batch_name "
            "FROM jobs j JOIN users u ON u.id = j.user_id "
            "LEFT JOIN sites s ON s.id = j.site_id "
            "LEFT JOIN batches b ON b.id = j.batch_id "
            + ("" if admin else "WHERE j.user_id = ? ")
            + "ORDER BY j.id DESC LIMIT 8",
            args,
        )
    return render(request, "home.html", user=user, recent=recent, counts=counts)


# ---------------------------------------------------------------------------
# Upload previews (HTMX partials — used by the New Site / Import pages)
# ---------------------------------------------------------------------------


@router.post("/upload/single")
async def upload_single(
    request: Request,
    file: UploadFile,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    form = await request.form()
    form_id = str(form.get("form_id") or "site-form")
    content = await file.read()
    if len(content) > MAX_UPLOAD_BYTES:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, form_id=form_id, error="File too large (200 MB max)")
    try:
        upload_id, _path = uploads_svc.save_upload(settings, file.filename or "load.csv", content)
        preview = uploads_svc.preview_load(settings, upload_id)
    except UploadError as exc:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, form_id=form_id, error=str(exc))
    return render(request, "partials/upload_result.html", user=user,
                  preview=preview, form_id=form_id, error=preview.error)


@router.post("/upload/single/nmi")
async def upload_single_nmi(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    """Re-preview after the user switches NMI."""
    form = await request.form()
    upload_id = str(form.get("upload_id") or "")
    nmi = str(form.get("nmi") or "")
    form_id = str(form.get("form_id") or "site-form")
    try:
        preview = uploads_svc.preview_load(settings, upload_id, nmi=nmi or None)
    except UploadError as exc:
        return render(request, "partials/upload_result.html", user=user,
                      preview=None, form_id=form_id, error=str(exc))
    return render(request, "partials/upload_result.html", user=user,
                  preview=preview, form_id=form_id, error=preview.error)


@router.post("/upload/batch")
async def upload_batch(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    """Stage a multi-file/ZIP upload and preview the sites it would create."""
    form = await request.form()
    files: list[tuple[str, bytes]] = []
    total = 0
    for f in form.getlist("files"):
        # Starlette's UploadFile is the base class (FastAPI's subclasses it);
        # raw form parsing yields the Starlette type.
        if not isinstance(f, StarletteUploadFile) or not f.filename:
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
# Legacy routes — the old function-first pages moved into the site-first flow
# ---------------------------------------------------------------------------


@router.get("/new/sizing")
@router.get("/new/tariff")
def legacy_new_single():
    return RedirectResponse("/sites", status_code=301)


@router.get("/new/sizing-batch")
def legacy_new_batch():
    return RedirectResponse("/sites/import", status_code=301)


# ---------------------------------------------------------------------------
# Shared job-creation helpers
# ---------------------------------------------------------------------------


def insert_job(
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
    site_id: Optional[int] = None,
    batch_id: Optional[int] = None,
) -> int:
    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir, "
            "nmi, assumptions_version_id, overrides_yaml, site_id, batch_id) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (
                function, kind, user_id, name, json.dumps(params), input_dir,
                nmi, assumptions_version_id, overrides_yaml, site_id, batch_id,
            ),
        )
        return cur.lastrowid


def _opt_float(v: str) -> Optional[float]:
    v = (v or "").strip()
    return float(v) if v else None


def build_sizing_params(
    *,
    solar_min: float, solar_max: float, solar_step: float,
    bess_min: float, bess_max: float, bess_step: float,
    dispatch: str,
    project_life_years: int,
    auto_range: bool,
    coarse_refine: bool,
    per_cell_tariff: bool,
    exclude_demand_tariffs: bool,
    include_rt5_rt6: bool,
    grid_import_cost_multiplier: float,
    solar_azimuth_deg: int = 0,
    tariff: str = "",
    capex_bess_per_kwh: str = "",
    stc_install: str = "",
    standing: Optional[dict] = None,
    for_batch: bool = False,
) -> tuple[Optional[dict], Optional[str]]:
    """Build the sizing params_json dict. Returns (params, error).

    Single runs carry the site's standing data under ``standing`` (the
    executor turns it into a SiteStandingData); batch runs leave it out —
    each member site's standing data travels in the run manifest instead.
    """
    if dispatch not in ("rule", "lp"):
        return None, "Bad dispatch"
    params: dict = {
        "solar_kw_range": [solar_min, solar_max, solar_step],
        "bess_kwh_range": [bess_min, bess_max, bess_step],
        ("dispatch" if for_batch else "sizing_dispatch"): dispatch,
        "project_life_years": project_life_years,
        "auto_range": auto_range,
        "coarse_refine": coarse_refine,
        "per_cell_tariff": per_cell_tariff,
        "exclude_demand_tariffs": exclude_demand_tariffs,
        "include_rt5_rt6": include_rt5_rt6,
        "grid_import_cost_multiplier": grid_import_cost_multiplier,
    }
    if not for_batch:
        params["solar_azimuth_deg"] = solar_azimuth_deg
        if tariff.strip():
            params["tariff"] = tariff.strip()
    if standing is not None:
        params["standing"] = standing
        # Mirrored scalars keep the run-assumptions page and any older
        # consumers of params_json readable.
        params["voltage"] = standing["voltage"]
        params["power_factor"] = standing["assumed_power_factor"]
    capex = _opt_float(capex_bess_per_kwh)
    if capex is not None:
        params["capex_bess_per_kwh"] = capex
    if stc_install.strip():
        try:
            y, m = stc_install.strip().split("-")
            params["stc_install_year"], params["stc_install_month"] = int(y), int(m)
        except ValueError:
            return None, "STC install date must be YYYY-MM"
    return params, None


def build_tariff_params(
    *,
    standing: dict,
    fy_end: str = "",
    include_rt5_rt6: bool = True,
    exclude_demand_tariffs: bool = False,
) -> tuple[Optional[dict], Optional[str]]:
    """Build the tariff params_json dict from standing data + options."""
    fy = (fy_end or "").strip()
    if fy:
        try:
            fy_val: Optional[int] = int(fy)
        except ValueError:
            return None, "FY end must be a year, e.g. 2027"
    else:
        fy_val = None
    return {
        "voltage": standing["voltage"],
        "power_factor": standing["assumed_power_factor"],
        "tni": standing["tni"],
        "distance_km": standing["distance_to_substation_km"],
        "cmd_kva": standing["cmd_kVA"],
        "fy_end": fy_val,
        "include_rt5_rt6": include_rt5_rt6,
        "exclude_demand_tariffs": exclude_demand_tariffs,
    }, None
