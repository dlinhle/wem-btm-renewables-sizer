"""Batch library: named collections of Sites, runnable as one job.

A batch *run* snapshots the batch's membership and each member's standing
data into ``DATA_DIR/batch_inputs/<uuid>/manifest.json`` at queue time —
the job's ``input_dir``. Load files are referenced from the sites' durable
dirs, not copied. Re-running the job replays the same manifest.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from pathlib import Path

from ..batch import _sanitise_project_name
from . import sites as sites_svc
from .config import Settings
from .db import connect, query_all, query_one


class BatchError(ValueError):
    pass


def get_batch(settings: Settings, batch_id: int, user: sqlite3.Row) -> sqlite3.Row:
    with connect(settings.db_path) as conn:
        batch = query_one(conn, "SELECT * FROM batches WHERE id = ?", (batch_id,))
    if batch is None:
        raise BatchError("No such batch")
    if user["role"] != "admin" and batch["user_id"] != user["id"]:
        raise BatchError("Not your batch")
    return batch


def list_batches(settings: Settings, user: sqlite3.Row) -> list[sqlite3.Row]:
    where = "" if user["role"] == "admin" else "WHERE b.user_id = ?"
    params = () if user["role"] == "admin" else (user["id"],)
    with connect(settings.db_path) as conn:
        return query_all(
            conn,
            f"""SELECT b.*, u.username,
                (SELECT COUNT(*) FROM batch_sites bs WHERE bs.batch_id = b.id) AS site_count,
                (SELECT COUNT(*) FROM jobs j WHERE j.batch_id = b.id) AS run_count
                FROM batches b JOIN users u ON u.id = b.user_id
                {where} ORDER BY b.id DESC""",
            params,
        )


def batch_members(settings: Settings, batch_id: int) -> list[sqlite3.Row]:
    with connect(settings.db_path) as conn:
        return query_all(
            conn,
            "SELECT s.* FROM batch_sites bs JOIN sites s ON s.id = bs.site_id "
            "WHERE bs.batch_id = ? ORDER BY bs.position, s.id",
            (batch_id,),
        )


def _check_site_ownership(
    conn: sqlite3.Connection, site_ids: list[int], user: sqlite3.Row
) -> None:
    """Every site added to a batch must belong to the batch owner (admin exempt)."""
    if not site_ids:
        return
    marks = ",".join("?" for _ in site_ids)
    rows = query_all(
        conn, f"SELECT id, user_id FROM sites WHERE id IN ({marks})", tuple(site_ids)
    )
    found = {r["id"]: r["user_id"] for r in rows}
    for sid in site_ids:
        if sid not in found:
            raise BatchError(f"No such site: {sid}")
        if user["role"] != "admin" and found[sid] != user["id"]:
            raise BatchError("You can only add your own sites to a batch")


def create_batch(
    settings: Settings, *, user: sqlite3.Row, name: str, site_ids: list[int]
) -> int:
    name = (name or "").strip()
    if not name:
        raise BatchError("Batch name is required")
    with connect(settings.db_path) as conn:
        _check_site_ownership(conn, site_ids, user)
        cur = conn.execute(
            "INSERT INTO batches (user_id, name) VALUES (?, ?)", (user["id"], name)
        )
        batch_id = cur.lastrowid
        for pos, sid in enumerate(site_ids):
            conn.execute(
                "INSERT OR IGNORE INTO batch_sites (batch_id, site_id, position) "
                "VALUES (?,?,?)",
                (batch_id, sid, pos),
            )
    return batch_id


def rename_batch(settings: Settings, batch_id: int, name: str) -> None:
    name = (name or "").strip()
    if not name:
        raise BatchError("Batch name is required")
    with connect(settings.db_path) as conn:
        conn.execute(
            "UPDATE batches SET name=?, updated_at=datetime('now') WHERE id=?",
            (name, batch_id),
        )


def add_sites(
    settings: Settings, batch_id: int, site_ids: list[int], user: sqlite3.Row
) -> None:
    with connect(settings.db_path) as conn:
        _check_site_ownership(conn, site_ids, user)
        row = query_one(
            conn,
            "SELECT COALESCE(MAX(position), -1) AS p FROM batch_sites WHERE batch_id=?",
            (batch_id,),
        )
        pos = (row["p"] if row else -1) + 1
        for i, sid in enumerate(site_ids):
            conn.execute(
                "INSERT OR IGNORE INTO batch_sites (batch_id, site_id, position) "
                "VALUES (?,?,?)",
                (batch_id, sid, pos + i),
            )


def remove_site(settings: Settings, batch_id: int, site_id: int) -> None:
    with connect(settings.db_path) as conn:
        conn.execute(
            "DELETE FROM batch_sites WHERE batch_id=? AND site_id=?",
            (batch_id, site_id),
        )


def delete_batch(settings: Settings, batch_id: int) -> None:
    with connect(settings.db_path) as conn:
        active = query_one(
            conn,
            "SELECT id FROM jobs WHERE batch_id=? AND status IN ('queued','running') LIMIT 1",
            (batch_id,),
        )
        if active:
            raise BatchError(f"Batch has an active run (#{active['id']}) — wait or cancel it")
        conn.execute("DELETE FROM batches WHERE id=?", (batch_id,))  # cascades membership


def batch_jobs(settings: Settings, batch_id: int) -> list[sqlite3.Row]:
    with connect(settings.db_path) as conn:
        return query_all(
            conn,
            "SELECT j.*, u.username FROM jobs j JOIN users u ON u.id = j.user_id "
            "WHERE j.batch_id = ? ORDER BY j.id DESC LIMIT 50",
            (batch_id,),
        )


def write_manifest(settings: Settings, *, batch: sqlite3.Row) -> Path:
    """Snapshot the batch's membership + standing data for one run.

    Returns the manifest dir (the job's ``input_dir``). Project names are
    sanitised and de-duplicated so each site gets a distinct output folder.
    """
    members = batch_members(settings, batch["id"])
    if not members:
        raise BatchError("Batch has no sites — add some first")
    dirpath = settings.batch_inputs_dir / uuid.uuid4().hex
    dirpath.mkdir(parents=True)
    used: set[str] = set()
    projects = []
    for site in members:
        base = _sanitise_project_name(site["name"])
        pname, n = base, 2
        while pname in used:
            pname, n = f"{base}-{n}", n + 1
        used.add(pname)
        load_path = sites_svc.site_load_file(settings, site["id"])
        projects.append({
            "site_id": site["id"],
            "name": pname,
            "load_path": str(load_path),
            "nmi": site["nmi"],
            "standing": sites_svc.standing_from_site(site),
        })
    manifest = {
        "batch_id": batch["id"],
        "batch_name": batch["name"],
        "projects": projects,
    }
    (dirpath / "manifest.json").write_text(
        json.dumps(manifest, indent=2), encoding="utf-8"
    )
    return dirpath
