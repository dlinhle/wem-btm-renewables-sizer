"""Batch pages: create from sites, membership editing, batch run launchers."""

from __future__ import annotations

import sqlite3

from fastapi import APIRouter, Depends, Form, Request
from fastapi.responses import RedirectResponse

from .. import assumptions as assumptions_svc
from .. import batches as batches_svc
from .. import sites as sites_svc
from ..auth import get_settings, require_user
from ..batches import BatchError
from ..config import Settings
from ..db import connect
from . import render
from .sites_routes import _resolve_overrides
from .submit import build_sizing_params, build_tariff_params, insert_job

router = APIRouter()


def _batch_or_none(settings: Settings, batch_id: int, user: sqlite3.Row):
    try:
        return batches_svc.get_batch(settings, batch_id, user)
    except BatchError:
        return None


def _detail_context(settings: Settings, batch, user) -> dict:
    members = batches_svc.batch_members(settings, batch["id"])
    member_ids = {m["id"] for m in members}
    available = [s for s in sites_svc.list_sites(settings, user) if s["id"] not in member_ids]
    jobs = batches_svc.batch_jobs(settings, batch["id"])
    return dict(batch=batch, members=members, available=available, jobs=jobs)


@router.get("/batches")
def batches_list(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batches = batches_svc.list_batches(settings, user)
    return render(request, "batches_list.html", user=user, batches=batches)


@router.get("/batches/new")
def batch_new(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    sites = sites_svc.list_sites(settings, user)
    return render(request, "batch_form.html", user=user, sites=sites)


@router.post("/batches")
async def batch_create(
    request: Request,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    form = await request.form()
    name = str(form.get("name") or "")
    site_ids = [int(v) for v in form.getlist("site_ids")]
    try:
        batch_id = batches_svc.create_batch(
            settings, user=user, name=name, site_ids=site_ids,
        )
    except (BatchError, ValueError) as exc:
        sites = sites_svc.list_sites(settings, user)
        return render(request, "batch_form.html", user=user, sites=sites, error=str(exc))
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.get("/batches/{batch_id}")
def batch_detail(
    request: Request,
    batch_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    return render(request, "batch_detail.html", user=user,
                  **_detail_context(settings, batch, user))


@router.post("/batches/{batch_id}")
def batch_rename(
    request: Request,
    batch_id: int,
    name: str = Form(""),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    try:
        batches_svc.rename_batch(settings, batch_id, name)
    except BatchError as exc:
        return render(request, "batch_detail.html", user=user, error=str(exc),
                      **_detail_context(settings, batch, user))
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/batches/{batch_id}/sites")
async def batch_add_sites(
    request: Request,
    batch_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    form = await request.form()
    site_ids = [int(v) for v in form.getlist("site_ids")]
    try:
        batches_svc.add_sites(settings, batch_id, site_ids, user)
    except BatchError as exc:
        return render(request, "batch_detail.html", user=user, error=str(exc),
                      **_detail_context(settings, batch, user))
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/batches/{batch_id}/sites/{site_id}/remove")
def batch_remove_site(
    batch_id: int,
    site_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is not None:
        batches_svc.remove_site(settings, batch_id, site_id)
    return RedirectResponse(f"/batches/{batch_id}", status_code=303)


@router.post("/batches/{batch_id}/delete")
def batch_delete(
    request: Request,
    batch_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    try:
        batches_svc.delete_batch(settings, batch_id)
    except BatchError as exc:
        return render(request, "batch_detail.html", user=user, error=str(exc),
                      **_detail_context(settings, batch, user))
    return RedirectResponse("/batches", status_code=303)


# ---------------------------------------------------------------------------
# Batch run launchers — standing data comes per-site from the run manifest
# ---------------------------------------------------------------------------


@router.get("/batches/{batch_id}/run/sizing")
def batch_run_sizing_form(
    request: Request,
    batch_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    return render(
        request, "batch_run_sizing.html", user=user, batch=batch,
        members=batches_svc.batch_members(settings, batch_id),
        active_version=active, active_yaml=active["yaml_text"] if active else "",
    )


@router.post("/batches/{batch_id}/run/sizing")
def batch_run_sizing(
    request: Request,
    batch_id: int,
    name: str = Form(""),
    solar_min: float = Form(0.0), solar_max: float = Form(500.0), solar_step: float = Form(50.0),
    bess_min: float = Form(0.0), bess_max: float = Form(500.0), bess_step: float = Form(50.0),
    dispatch: str = Form("lp"),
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
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)

    def _err(msg: str):
        with connect(settings.db_path) as conn:
            active = assumptions_svc.active_version(conn)
        return render(request, "batch_run_sizing.html", user=user, batch=batch,
                      members=batches_svc.batch_members(settings, batch_id),
                      error=msg, active_version=active,
                      active_yaml=overrides_yaml or (active["yaml_text"] if active else ""))

    params, err = build_sizing_params(
        solar_min=solar_min, solar_max=solar_max, solar_step=solar_step,
        bess_min=bess_min, bess_max=bess_max, bess_step=bess_step,
        dispatch=dispatch, project_life_years=project_life_years,
        auto_range=auto_range, coarse_refine=coarse_refine,
        per_cell_tariff=per_cell_tariff,
        exclude_demand_tariffs=exclude_demand_tariffs,
        include_rt5_rt6=include_rt5_rt6,
        grid_import_cost_multiplier=grid_import_cost_multiplier,
        capex_bess_per_kwh=capex_bess_per_kwh, stc_install=stc_install,
        for_batch=True,
    )
    if err:
        return _err(err)
    version_id, overrides, err = _resolve_overrides(settings, overrides_yaml)
    if err:
        return _err(err)
    try:
        manifest_dir = batches_svc.write_manifest(settings, batch=batch)
    except (BatchError, sites_svc.SiteError) as exc:
        return _err(str(exc))
    job_id = insert_job(
        settings, function="sizing", kind="batch", user_id=user["id"],
        name=name.strip() or f"{batch['name']} sizing",
        params=params, input_dir=str(manifest_dir), nmi=None,
        assumptions_version_id=version_id, overrides_yaml=overrides,
        batch_id=batch_id,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)


@router.get("/batches/{batch_id}/run/tariff")
def batch_run_tariff_form(
    request: Request,
    batch_id: int,
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)
    return render(request, "batch_run_tariff.html", user=user, batch=batch,
                  members=batches_svc.batch_members(settings, batch_id))


@router.post("/batches/{batch_id}/run/tariff")
def batch_run_tariff(
    request: Request,
    batch_id: int,
    name: str = Form(""),
    fy_end: str = Form(""),
    include_rt5_rt6: bool = Form(True),
    exclude_demand_tariffs: bool = Form(False),
    user: sqlite3.Row = Depends(require_user),
    settings: Settings = Depends(get_settings),
):
    batch = _batch_or_none(settings, batch_id, user)
    if batch is None:
        return RedirectResponse("/batches", status_code=303)

    def _err(msg: str):
        return render(request, "batch_run_tariff.html", user=user, batch=batch,
                      members=batches_svc.batch_members(settings, batch_id), error=msg)

    # Standing data is per-site (manifest); these params only carry the
    # batch-level pricing options + a fallback standing set.
    params, err = build_tariff_params(
        standing=sites_svc.standing_from_form(),
        fy_end=fy_end,
        include_rt5_rt6=include_rt5_rt6,
        exclude_demand_tariffs=exclude_demand_tariffs,
    )
    if err:
        return _err(err)
    try:
        manifest_dir = batches_svc.write_manifest(settings, batch=batch)
    except (BatchError, sites_svc.SiteError) as exc:
        return _err(str(exc))
    job_id = insert_job(
        settings, function="tariff", kind="batch", user_id=user["id"],
        name=name.strip() or f"{batch['name']} tariff",
        params=params, input_dir=str(manifest_dir), nmi=None,
        assumptions_version_id=None, overrides_yaml=None,
        batch_id=batch_id,
    )
    return RedirectResponse(f"/jobs/{job_id}", status_code=303)
