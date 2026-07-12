"""Site library pages: import (single + bulk), detail, edit, run launchers."""

from __future__ import annotations

import sqlite3
from typing import Optional

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import assumptions as assumptions_svc
from .. import batches as batches_svc
from .. import sites as sites_svc
from ..auth import get_settings, require_user
from ..config import Settings
from ..db import connect
from ..sites import SiteError
from . import render
from .submit import build_sizing_params, build_tariff_params, insert_job

router = APIRouter()


def _standing_form(
    voltage: str, power_factor: float, tni: str, distance_km: float, cmd_kva: str
) -> dict:
    return sites_svc.standing_from_form(
        voltage=voltage, power_factor=power_factor, tni=tni,
        distance_km=distance_km, cmd_kva=cmd_kva,
    )


# ---------------------------------------------------------------------------
# Library + import
# ---------------------------------------------------------------------------


@router.get("/sites")
def sites_list(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    sites = sites_svc.list_sites(settings, user)
    return render(request, "sites_list.html", user=user, sites=sites)


@router.get("/sites/new")
def site_new(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
):
    return render(request, "site_new.html", user=user)


@router.post("/sites")
def site_create(
    request: Request,
    name: str = Form(""),
    upload_id: str = Form(...),
    nmi: str = Form(""),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    tni: str = Form("WMUR"),
    distance_km: float = Form(0.0),
    cmd_kva: str = Form(""),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    try:
        standing = _standing_form(voltage, power_factor, tni, distance_km, cmd_kva)
        site_id = sites_svc.create_site(
            settings, user_id=user["id"], name=name,
            upload_id=upload_id, nmi=nmi.strip() or None, standing=standing,
        )
    except (SiteError, ValueError) as exc:
        return render(request, "site_new.html", user=user, error=str(exc))
    return RedirectResponse(f"/sites/{site_id}", status_code=303)


@router.get("/sites/import")
def site_import(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
):
    return render(request, "site_import.html", user=user)


@router.post("/sites/import")
async def site_import_create(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    form = await request.form()
    upload_id = str(form.get("upload_id") or "")
    batch_name = str(form.get("batch_name") or "").strip()
    # Parallel arrays from the preview table: project keys + edited names.
    projects = [str(v) for v in form.getlist("project")]
    names = [str(v) for v in form.getlist("site_name")]
    name_map = dict(zip(projects, names))
    try:
        created, errors = sites_svc.bulk_create_sites(
            settings, user_id=user["id"], upload_id=upload_id, names=name_map,
        )
    except (SiteError, ValueError) as exc:
        return render(request, "site_import.html", user=user, error=str(exc))
    batch_id: Optional[int] = None
    if batch_name and created:
        batch_id = batches_svc.create_batch(
            settings, user=user, name=batch_name, site_ids=created,
        )
    if errors:
        return render(
            request, "site_import.html", user=user,
            created=len(created), errors=errors, batch_id=batch_id,
        )
    if batch_id is not None:
        return RedirectResponse(f"/batches/{batch_id}", status_code=303)
    return RedirectResponse("/sites", status_code=303)


# ---------------------------------------------------------------------------
# Detail / edit / delete
# ---------------------------------------------------------------------------


def _site_or_none(settings: Settings, site_id: int, user: sqlite3.Row):
    try:
        return sites_svc.get_site(settings, site_id, user), None
    except SiteError as exc:
        return None, str(exc)


@router.get("/sites/{site_id}")
def site_detail(
    request: Request,
    site_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    site, err = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    jobs = sites_svc.site_jobs(settings, site_id)
    return render(request, "site_detail.html", user=user, site=site, jobs=jobs)


@router.post("/sites/{site_id}")
def site_update(
    request: Request,
    site_id: int,
    name: str = Form(""),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    tni: str = Form("WMUR"),
    distance_km: float = Form(0.0),
    cmd_kva: str = Form(""),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    site, err = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    try:
        standing = _standing_form(voltage, power_factor, tni, distance_km, cmd_kva)
        sites_svc.update_site(settings, site_id, name=name, standing=standing)
    except (SiteError, ValueError) as exc:
        jobs = sites_svc.site_jobs(settings, site_id)
        return render(request, "site_detail.html", user=user, site=site,
                      jobs=jobs, error=str(exc))
    return RedirectResponse(f"/sites/{site_id}", status_code=303)


@router.post("/sites/{site_id}/delete")
def site_delete(
    request: Request,
    site_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    site, err = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    try:
        sites_svc.delete_site(settings, site_id)
    except SiteError as exc:
        jobs = sites_svc.site_jobs(settings, site_id)
        return render(request, "site_detail.html", user=user, site=site,
                      jobs=jobs, error=str(exc))
    return RedirectResponse("/sites", status_code=303)


# ---------------------------------------------------------------------------
# Run launchers
# ---------------------------------------------------------------------------


@router.get("/sites/{site_id}/run/sizing")
def site_run_sizing_form(
    request: Request,
    site_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    site, err = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    return render(
        request, "site_run_sizing.html", user=user, site=site,
        active_version=active, active_yaml=active["yaml_text"] if active else "",
    )


@router.post("/sites/{site_id}/run/sizing")
def site_run_sizing(
    request: Request,
    site_id: int,
    name: str = Form(""),
    solar_min: float = Form(0.0), solar_max: float = Form(500.0), solar_step: float = Form(50.0),
    bess_min: float = Form(0.0), bess_max: float = Form(500.0), bess_step: float = Form(50.0),
    dispatch: str = Form("lp"),
    voltage: str = Form("LV"),
    power_factor: float = Form(0.9),
    tni: str = Form("WMUR"),
    distance_km: float = Form(0.0),
    cmd_kva: str = Form(""),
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
    site, _ = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)

    def _err(msg: str):
        with connect(settings.db_path) as conn:
            active = assumptions_svc.active_version(conn)
        return render(request, "site_run_sizing.html", user=user, site=site,
                      error=msg, active_version=active,
                      active_yaml=overrides_yaml or (active["yaml_text"] if active else ""))

    try:
        standing = _standing_form(voltage, power_factor, tni, distance_km, cmd_kva)
    except (SiteError, ValueError) as exc:
        return _err(str(exc))
    params, err = build_sizing_params(
        solar_min=solar_min, solar_max=solar_max, solar_step=solar_step,
        bess_min=bess_min, bess_max=bess_max, bess_step=bess_step,
        dispatch=dispatch, project_life_years=project_life_years,
        auto_range=auto_range, coarse_refine=coarse_refine,
        per_cell_tariff=per_cell_tariff,
        exclude_demand_tariffs=exclude_demand_tariffs,
        include_rt5_rt6=include_rt5_rt6,
        grid_import_cost_multiplier=grid_import_cost_multiplier,
        solar_azimuth_deg=solar_azimuth_deg, tariff=tariff,
        capex_bess_per_kwh=capex_bess_per_kwh, stc_install=stc_install,
        standing=standing,
    )
    if err:
        return _err(err)
    version_id, overrides, err = _resolve_overrides(settings, overrides_yaml)
    if err:
        return _err(err)
    job_id = insert_job(
        settings, function="sizing", kind="single", user_id=user["id"],
        name=name.strip() or f"{site['name']} sizing",
        params=params, input_dir=str(sites_svc.site_dir(settings, site_id)),
        nmi=site["nmi"], assumptions_version_id=version_id,
        overrides_yaml=overrides, site_id=site_id,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/sites/{site_id}/run/tariff")
def site_run_tariff_form(
    request: Request,
    site_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    site, err = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    return render(request, "site_run_tariff.html", user=user, site=site)


@router.post("/sites/{site_id}/run/tariff")
def site_run_tariff(
    request: Request,
    site_id: int,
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
    site, _ = _site_or_none(settings, site_id, user)
    if site is None:
        return RedirectResponse("/sites", status_code=303)
    try:
        standing = _standing_form(voltage, power_factor, tni, distance_km, cmd_kva)
    except (SiteError, ValueError) as exc:
        return render(request, "site_run_tariff.html", user=user, site=site, error=str(exc))
    params, err = build_tariff_params(
        standing=standing, fy_end=fy_end,
        include_rt5_rt6=include_rt5_rt6,
        exclude_demand_tariffs=exclude_demand_tariffs,
    )
    if err:
        return render(request, "site_run_tariff.html", user=user, site=site, error=err)
    job_id = insert_job(
        settings, function="tariff", kind="single", user_id=user["id"],
        name=name.strip() or f"{site['name']} tariff",
        params=params, input_dir=str(sites_svc.site_dir(settings, site_id)),
        nmi=site["nmi"], assumptions_version_id=None, overrides_yaml=None,
        site_id=site_id,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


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
