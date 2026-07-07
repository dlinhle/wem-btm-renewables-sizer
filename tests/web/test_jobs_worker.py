"""Job worker execution: sizing single (small grid), tariff single/batch, ZIP export."""

from __future__ import annotations

import json
import shutil
import zipfile

from wem_solar_bess_optimiser.web import jobs as jobs_svc
from wem_solar_bess_optimiser.web.db import connect, query_one

from conftest import CSV_FIXTURE


def _insert_job(settings, *, function, kind, params, input_dir, name="test",
                nmi=None, status="running") -> int:
    with connect(settings.db_path) as conn:
        user_id = query_one(conn, "SELECT id FROM users WHERE username='alice'")["id"]
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir, nmi) VALUES (?,?,?,?,?,?,?,?)",
            (function, kind, user_id, name, status, json.dumps(params),
             str(input_dir), nmi),
        )
        return cur.lastrowid


def _stage_single_upload(settings) -> str:
    d = settings.uploads_dir / ("t" * 32)
    d.mkdir(parents=True, exist_ok=True)
    shutil.copy(CSV_FIXTURE, d / "load.csv")
    return str(d)


def test_sizing_single_small_grid(settings, seeded_users):
    input_dir = _stage_single_upload(settings)
    job_id = _insert_job(
        settings, function="sizing", kind="single",
        params={
            "solar_kw_range": [0, 50, 50],
            "bess_kwh_range": [0, 50, 50],
            "sizing_dispatch": "rule",
            "per_cell_tariff": False,
        },
        input_dir=input_dir,
    )
    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "succeeded", job["error"]
    out = settings.runs_dir / str(job_id)
    assert (out / "report.html").exists()
    assert (out / "report.pdf").exists()
    assert (out / "assumptions.json").exists()
    assert (out / "cost_stack.yaml").exists()
    assert (out / "job.log").exists()
    result = json.loads(job["result_json"])
    assert result["n_configs"] == 4
    assert "best" in result


def test_tariff_single(settings, seeded_users):
    input_dir = _stage_single_upload(settings)
    job_id = _insert_job(
        settings, function="tariff", kind="single",
        params={"voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
                "distance_km": 0.0, "cmd_kva": None, "fy_end": None,
                "include_rt5_rt6": True, "exclude_demand_tariffs": False},
        input_dir=input_dir,
    )
    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "succeeded", job["error"]
    out = settings.tariff_dir / str(job_id)
    for name in ("report.html", "report.pdf", "candidates.csv", "selection.json"):
        assert (out / name).exists(), name
    result = json.loads(job["result_json"])
    assert result["chosen"]
    assert result["candidates"]


def test_tariff_batch(settings, seeded_users):
    root = settings.uploads_dir / ("b" * 32)
    for proj in ("site_a", "site_b"):
        (root / proj).mkdir(parents=True)
        shutil.copy(CSV_FIXTURE, root / proj / "load.csv")
    job_id = _insert_job(
        settings, function="tariff", kind="batch",
        params={"voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
                "distance_km": 0.0, "cmd_kva": None, "fy_end": None,
                "include_rt5_rt6": True, "exclude_demand_tariffs": False},
        input_dir=root,
    )
    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "succeeded", job["error"]
    out = settings.tariff_dir / str(job_id)
    assert (out / "summary.html").exists()
    assert (out / "summary.pdf").exists()
    assert (out / "site_a" / "report.html").exists()
    assert (out / "site_b" / "report.pdf").exists()
    result = json.loads(job["result_json"])
    assert len(result["projects"]) == 2
    assert all(p["ok"] for p in result["projects"])


def test_orphan_recovery(settings, seeded_users):
    job_id = _insert_job(
        settings, function="sizing", kind="single", params={},
        input_dir="x", status="running",
    )
    jobs_svc.recover_orphans(settings)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "failed"
    assert "orphaned" in job["error"]


def test_claim_is_atomic(settings, seeded_users):
    job_id = _insert_job(
        settings, function="sizing", kind="single", params={},
        input_dir="x", status="queued",
    )
    assert jobs_svc._claim_next(settings) == job_id
    assert jobs_svc._claim_next(settings) is None


def test_failed_job_records_error(settings, seeded_users):
    job_id = _insert_job(
        settings, function="sizing", kind="single",
        params={"sizing_dispatch": "rule"},
        input_dir=str(settings.uploads_dir / "missing"),
    )
    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "failed"
    assert job["error"]


def test_zip_download_of_completed_job(user_client, settings, seeded_users):
    input_dir = _stage_single_upload(settings)
    job_id = _insert_job(
        settings, function="tariff", kind="single",
        params={"voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
                "distance_km": 0.0, "cmd_kva": None, "fy_end": None,
                "include_rt5_rt6": True, "exclude_demand_tariffs": False},
        input_dir=input_dir,
    )
    jobs_svc.execute_job(settings, job_id)
    resp = user_client.get(f"/jobs/{job_id}/download.zip")
    assert resp.status_code == 200
    assert resp.headers["content-type"] == "application/zip"
    import io

    with zipfile.ZipFile(io.BytesIO(resp.content)) as zf:
        names = zf.namelist()
    assert any(n.endswith("report.html") for n in names)
    assert any(n.endswith("report.pdf") for n in names)
    # transient zip cleaned up after response
    assert not list(settings.tmp_dir.glob("*.zip"))
