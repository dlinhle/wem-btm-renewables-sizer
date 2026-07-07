"""Sizing batch job through the worker (slow — two small real sweeps)."""

from __future__ import annotations

import json
import shutil

import pytest

from wem_solar_bess_optimiser.web import jobs as jobs_svc
from wem_solar_bess_optimiser.web.db import connect, query_one

from conftest import CSV_FIXTURE


@pytest.mark.slow
def test_sizing_batch_two_projects(settings, seeded_users):
    root = settings.uploads_dir / ("c" * 32)
    for proj in ("alpha", "beta"):
        (root / proj).mkdir(parents=True)
        shutil.copy(CSV_FIXTURE, root / proj / "load.csv")

    with connect(settings.db_path) as conn:
        user_id = query_one(conn, "SELECT id FROM users WHERE username='alice'")["id"]
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir) VALUES ('sizing', 'batch', ?, 'batch test', 'running', ?, ?)",
            (
                user_id,
                json.dumps({
                    "solar_kw_range": [0, 50, 50],
                    "bess_kwh_range": [0, 50, 50],
                    "dispatch": "rule",
                    "auto_range": False,
                    "per_cell_tariff": False,
                }),
                str(root),
            ),
        )
        job_id = cur.lastrowid

    jobs_svc.execute_job(settings, job_id)

    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id = ?", (job_id,))
    assert job["status"] == "succeeded", job["error"]

    from pathlib import Path

    batch_dir = Path(job["output_dir"])
    assert (batch_dir / "batch_summary.html").exists()
    assert (batch_dir / "batch_summary.pdf").exists()
    assert (batch_dir / "batch_index.json").exists()

    result = json.loads(job["result_json"])
    assert len(result["projects"]) == 2
    assert all(p["success"] for p in result["projects"])
    # per-project report bundles exist under the batch dir
    for p in result["projects"]:
        assert (Path(p["output_dir"]) / "report.html").exists()
