"""Site library: durable named load profiles + standing data.

A Site is the unit of import: one load file (CSV or NEM12, one NMI) stored
under ``DATA_DIR/sites/<site_id>/`` plus the site's standing data (voltage,
power factor, TNI, distance to substation, contract max demand). Sizing and
tariff runs both launch from a Site; Batches group Sites.

The site dir holds exactly one file — jobs point their ``input_dir`` at it
and ``jobs._load_file_for`` picks ``files[0]``.
"""

from __future__ import annotations

import shutil
import sqlite3
from pathlib import Path
from typing import Optional

from .. import api
from . import uploads as uploads_svc
from .config import Settings
from .db import connect, query_all, query_one


class SiteError(ValueError):
    pass


def site_dir(settings: Settings, site_id: int) -> Path:
    return settings.sites_dir / str(site_id)


def site_load_file(settings: Settings, site_id: int) -> Path:
    d = site_dir(settings, site_id)
    files = sorted(p for p in d.iterdir() if p.is_file()) if d.is_dir() else []
    if not files:
        raise SiteError(f"Site {site_id} has no stored load file")
    return files[0]


def standing_from_form(
    *,
    voltage: str = "LV",
    power_factor: float = 0.9,
    tni: str = "WMUR",
    distance_km: float = 0.0,
    cmd_kva: str = "",
) -> dict:
    """Normalise standing-data form fields into SiteStandingData kwargs."""
    if voltage not in ("LV", "HV"):
        raise SiteError("Voltage must be LV or HV")
    pf = float(power_factor)
    if not (0 < pf <= 1):
        raise SiteError("Power factor must be in (0, 1]")
    cmd = str(cmd_kva).strip()
    return {
        "tni": (tni or "WMUR").strip() or "WMUR",
        "distance_to_substation_km": float(distance_km or 0.0),
        "voltage": voltage,
        "cmd_kVA": float(cmd) if cmd else None,
        "assumed_power_factor": pf,
    }


def standing_from_site(site: sqlite3.Row) -> dict:
    """Site row → SiteStandingData kwargs (the manifest/params shape)."""
    return {
        "tni": site["tni"],
        "distance_to_substation_km": site["distance_to_substation_km"],
        "voltage": site["voltage"],
        "cmd_kVA": site["cmd_kva"],
        "assumed_power_factor": site["power_factor"],
    }


def get_site(settings: Settings, site_id: int, user: sqlite3.Row) -> sqlite3.Row:
    with connect(settings.db_path) as conn:
        site = query_one(conn, "SELECT * FROM sites WHERE id = ?", (site_id,))
    if site is None:
        raise SiteError("No such site")
    if user["role"] != "admin" and site["user_id"] != user["id"]:
        raise SiteError("Not your site")
    return site


def list_sites(settings: Settings, user: sqlite3.Row) -> list[sqlite3.Row]:
    where = "" if user["role"] == "admin" else "WHERE s.user_id = ?"
    params = () if user["role"] == "admin" else (user["id"],)
    with connect(settings.db_path) as conn:
        return query_all(
            conn,
            f"""SELECT s.*, u.username,
                (SELECT COUNT(*) FROM jobs j WHERE j.site_id = s.id) AS run_count,
                (SELECT COUNT(*) FROM batch_sites bs WHERE bs.site_id = s.id) AS batch_count
                FROM sites s JOIN users u ON u.id = s.user_id
                {where} ORDER BY s.id DESC""",
            params,
        )


def create_site(
    settings: Settings,
    *,
    user_id: int,
    name: str,
    upload_id: str,
    nmi: Optional[str] = None,
    standing: dict,
) -> int:
    """Create a Site from a staged upload; consumes the staging dir."""
    name = (name or "").strip()
    if not name:
        raise SiteError("Site name is required")
    preview = uploads_svc.preview_load(settings, upload_id, nmi=nmi or None)
    if preview.error:
        raise SiteError(preview.error)
    upload_dir = uploads_svc.resolve_upload(settings, upload_id)
    src = uploads_svc.single_load_file(upload_dir)
    site_id = _insert_site(
        settings, user_id=user_id, name=name, nmi=preview.nmi,
        source_type=preview.source_type, load_filename=src.name,
        annual_mwh=preview.annual_mwh, period_start=preview.start,
        period_end=preview.end, standing=standing,
    )
    try:
        dest = site_dir(settings, site_id)
        dest.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest / src.name)
    except OSError:
        with connect(settings.db_path) as conn:
            conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
        raise
    shutil.rmtree(upload_dir, ignore_errors=True)
    return site_id


def bulk_create_sites(
    settings: Settings,
    *,
    user_id: int,
    upload_id: str,
    names: Optional[dict[str, str]] = None,
    standing: Optional[dict] = None,
) -> tuple[list[int], list[tuple[str, str]]]:
    """One Site per project in a staged batch upload.

    ``names`` maps project key → user-edited site name. Standing data
    defaults (edit per site afterwards). Returns (created_ids, errors)
    where errors is [(project, message)] — a multi-NMI NEM12 file must be
    imported individually so the NMI can be chosen.
    """
    standing = standing or standing_from_form()
    created: list[int] = []
    errors: list[tuple[str, str]] = []
    projects = uploads_svc.batch_projects(settings, upload_id)
    if not projects:
        raise SiteError("No projects found in the upload")
    for project, load_path in projects:
        display = (names or {}).get(project, "").strip() or project
        try:
            if uploads_svc.is_nem12(load_path):
                nmis = uploads_svc.list_nmis(load_path)
                if len(nmis) > 1:
                    raise SiteError(
                        f"{len(nmis)} NMIs in file — import this site individually "
                        "to choose one"
                    )
            series = api.load_profile(load_path)
            site_id = _insert_site(
                settings, user_id=user_id, name=display,
                nmi=str(series.attrs.get("nmi") or "") or None,
                source_type="NEM12" if uploads_svc.is_nem12(load_path) else "CSV",
                load_filename=uploads_svc.sanitise_filename(load_path.name),
                annual_mwh=round(float(series.sum()) / 1000.0, 1),
                period_start=str(series.index[0].date()),
                period_end=str(series.index[-1].date()),
                standing=standing,
            )
            dest = site_dir(settings, site_id)
            dest.mkdir(parents=True, exist_ok=True)
            shutil.copy2(load_path, dest / uploads_svc.sanitise_filename(load_path.name))
            created.append(site_id)
        except Exception as exc:  # per-project isolation, mirror batch runs
            errors.append((project, str(exc)))
    upload_dir = uploads_svc.resolve_upload(settings, upload_id)
    shutil.rmtree(upload_dir, ignore_errors=True)
    return created, errors


def _insert_site(
    settings: Settings, *, user_id: int, name: str, nmi: Optional[str],
    source_type: str, load_filename: str, annual_mwh: Optional[float],
    period_start: Optional[str], period_end: Optional[str], standing: dict,
) -> int:
    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO sites (user_id, name, nmi, source_type, load_filename, "
            "annual_mwh, period_start, period_end, voltage, power_factor, tni, "
            "distance_to_substation_km, cmd_kva) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (
                user_id, name, nmi, source_type, load_filename,
                annual_mwh, period_start, period_end,
                standing["voltage"], standing["assumed_power_factor"],
                standing["tni"], standing["distance_to_substation_km"],
                standing["cmd_kVA"],
            ),
        )
        return cur.lastrowid


def update_site(settings: Settings, site_id: int, *, name: str, standing: dict) -> None:
    name = (name or "").strip()
    if not name:
        raise SiteError("Site name is required")
    with connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE sites SET name=?, voltage=?, power_factor=?, tni=?, "
            "distance_to_substation_km=?, cmd_kva=?, updated_at=datetime('now') "
            "WHERE id=?",
            (
                name, standing["voltage"], standing["assumed_power_factor"],
                standing["tni"], standing["distance_to_substation_km"],
                standing["cmd_kVA"], site_id,
            ),
        )


def delete_site(settings: Settings, site_id: int) -> None:
    """Delete a Site. Blocked while it belongs to a Batch or has an active job."""
    with connect(settings.db_path) as conn:
        in_batch = query_one(
            conn,
            "SELECT b.name FROM batch_sites bs JOIN batches b ON b.id = bs.batch_id "
            "WHERE bs.site_id = ? LIMIT 1",
            (site_id,),
        )
        if in_batch:
            raise SiteError(
                f"Site is in batch “{in_batch['name']}” — remove it from the batch first"
            )
        active = query_one(
            conn,
            "SELECT id FROM jobs WHERE site_id = ? AND status IN ('queued','running') LIMIT 1",
            (site_id,),
        )
        if active:
            raise SiteError(f"Site has an active run (#{active['id']}) — wait or cancel it")
        conn.execute("DELETE FROM sites WHERE id = ?", (site_id,))
    shutil.rmtree(site_dir(settings, site_id), ignore_errors=True)


def site_jobs(settings: Settings, site_id: int) -> list[sqlite3.Row]:
    with connect(settings.db_path) as conn:
        return query_all(
            conn,
            "SELECT j.*, u.username FROM jobs j JOIN users u ON u.id = j.user_id "
            "WHERE j.site_id = ? ORDER BY j.id DESC LIMIT 50",
            (site_id,),
        )
