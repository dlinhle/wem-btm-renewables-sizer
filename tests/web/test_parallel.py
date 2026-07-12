"""Bounded parallelism: WorkerBudget atomicity, worker pool, cancel, prune."""

from __future__ import annotations

import json
import os
import threading
import time
from pathlib import Path

import pytest

from wem_solar_bess_optimiser.batch import BatchProject, run_batch
from wem_solar_bess_optimiser.utils.concurrency import RunCancelled, WorkerBudget
from wem_solar_bess_optimiser.web import jobs as jobs_svc
from wem_solar_bess_optimiser.web.config import Settings
from wem_solar_bess_optimiser.web.db import connect, init_schema, query_one

from conftest import CSV_FIXTURE


# ---------------------------------------------------------------------------
# WorkerBudget
# ---------------------------------------------------------------------------


def test_worker_budget_reserve_is_atomic_no_deadlock():
    """Two concurrent reserve(3) on a budget of 4 must serialize, not
    deadlock (the failure mode of taking permits one at a time)."""
    budget = WorkerBudget(4)
    holders = []
    lock = threading.Lock()
    max_concurrent = 0

    def worker():
        nonlocal max_concurrent
        with budget.reserve(3):
            with lock:
                holders.append(1)
                max_concurrent = max(max_concurrent, len(holders))
            time.sleep(0.05)
            with lock:
                holders.pop()

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert not any(t.is_alive() for t in threads), "deadlocked"
    assert max_concurrent == 1  # 3+3 > 4 → strictly serialized
    assert budget.available == 4


def test_worker_budget_allows_parallel_within_budget():
    budget = WorkerBudget(4)
    max_concurrent = 0
    count = 0
    lock = threading.Lock()

    def worker():
        nonlocal max_concurrent, count
        with budget.reserve(2):
            with lock:
                count += 1
                max_concurrent = max(max_concurrent, count)
            time.sleep(0.05)
            with lock:
                count -= 1

    threads = [threading.Thread(target=worker) for _ in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=10)
    assert max_concurrent == 2  # 2+2 fits, third waits


def test_worker_budget_clamps_oversized_requests():
    budget = WorkerBudget(2)
    with budget.reserve(10):  # clamped to 2 rather than deadlocking forever
        assert budget.available == 0
    assert budget.available == 2


# ---------------------------------------------------------------------------
# Worker pool runs jobs concurrently
# ---------------------------------------------------------------------------


def test_worker_pool_runs_jobs_concurrently(tmp_path, monkeypatch):
    settings = Settings(
        data_dir=tmp_path / "data", secret_key="t", sweep_workers=1,
        cookie_secure=False, worker_budget=4, max_concurrent_jobs=2,
        batch_site_workers=0,
    )
    settings.ensure_dirs()
    init_schema(settings.db_path)
    with connect(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES ('u','x','user')"
        )
        for i in range(2):
            conn.execute(
                "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir) "
                "VALUES ('sizing','single',1,?, '{}', 'x')",
                (f"stub {i}",),
            )

    both_running = threading.Event()
    release = threading.Event()
    running = []
    lock = threading.Lock()

    def stub_executor(settings_, job, progress, budget=None):
        with lock:
            running.append(job["id"])
            if len(running) == 2:
                both_running.set()
        assert release.wait(timeout=15), "second job never started concurrently"
        return str(tmp_path), "{}"

    monkeypatch.setitem(jobs_svc._EXECUTORS, ("sizing", "single"), stub_executor)
    threads, stop = jobs_svc.start_workers(settings)
    try:
        assert both_running.wait(timeout=15), "jobs did not run concurrently"
        release.set()
        deadline = time.monotonic() + 15
        while time.monotonic() < deadline:
            with connect(settings.db_path) as conn:
                n = query_one(
                    conn, "SELECT COUNT(*) AS c FROM jobs WHERE status='succeeded'"
                )["c"]
            if n == 2:
                break
            time.sleep(0.2)
        assert n == 2
    finally:
        release.set()
        stop.set()
        for t in threads:
            t.join(timeout=5)


# ---------------------------------------------------------------------------
# Cancellation
# ---------------------------------------------------------------------------


def test_run_batch_cancel_propagates_from_parallel_sites(tmp_path, monkeypatch):
    """RunCancelled must abort the whole batch — not be recorded as a
    per-project failure with the batch then 'succeeding'."""
    import wem_solar_bess_optimiser.batch as batch_mod

    def fake_load_profile(path, nmi=None):
        raise RunCancelled()

    monkeypatch.setattr(batch_mod, "load_profile", fake_load_profile)
    projects = [
        BatchProject(name=f"p{i}", load_path=tmp_path / f"p{i}.csv") for i in range(3)
    ]
    with pytest.raises(RunCancelled):
        run_batch(
            projects=projects, batch_outputs=tmp_path / "out",
            batch_name="cancelme", site_workers=2, dispatch="rule",
        )


def test_run_batch_ordinary_errors_stay_isolated(tmp_path, monkeypatch):
    """Non-cancel failures still only fail their own project."""
    import wem_solar_bess_optimiser.batch as batch_mod

    def fake_load_profile(path, nmi=None):
        raise ValueError(f"bad file {Path(path).name}")

    monkeypatch.setattr(batch_mod, "load_profile", fake_load_profile)
    projects = [
        BatchProject(name=f"p{i}", load_path=tmp_path / f"p{i}.csv") for i in range(2)
    ]
    result = run_batch(
        projects=projects, batch_outputs=tmp_path / "out",
        batch_name="isolated", site_workers=2, dispatch="rule",
    )
    assert len(result.projects) == 2
    assert all(not p.success and "bad file" in p.error for p in result.projects)


def test_cancel_requested_batch_job_cancels(settings, seeded_users):
    """Web path: a batch job with cancel_requested set stops as 'cancelled'."""
    root = settings.batch_inputs_dir / ("d" * 32)
    root.mkdir(parents=True)
    (root / "manifest.json").write_text(json.dumps({
        "batch_id": None, "batch_name": "x",
        "projects": [{"site_id": 1, "name": "p1",
                      "load_path": str(CSV_FIXTURE), "nmi": None, "standing": None}],
    }), encoding="utf-8")
    with connect(settings.db_path) as conn:
        user_id = query_one(conn, "SELECT id FROM users WHERE username='alice'")["id"]
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, cancel_requested, "
            "params_json, input_dir) VALUES ('sizing','batch',?, 'c', 'running', 1, ?, ?)",
            (user_id, json.dumps({"dispatch": "rule"}), str(root)),
        )
        job_id = cur.lastrowid
    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
    assert job["status"] == "cancelled"


# ---------------------------------------------------------------------------
# prune_batch_inputs
# ---------------------------------------------------------------------------


def test_prune_batch_inputs(settings, seeded_users):
    referenced = settings.batch_inputs_dir / ("a" * 32)
    orphan = settings.batch_inputs_dir / ("b" * 32)
    referenced.mkdir(parents=True)
    orphan.mkdir(parents=True)
    fresh_upload = settings.uploads_dir / ("c" * 32)
    stale_upload = settings.uploads_dir / ("d" * 32)
    fresh_upload.mkdir(parents=True)
    stale_upload.mkdir(parents=True)
    old = time.time() - 48 * 3600
    os.utime(stale_upload, (old, old))

    with connect(settings.db_path) as conn:
        user_id = query_one(conn, "SELECT id FROM users WHERE username='alice'")["id"]
        conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir) "
            "VALUES ('sizing','batch',?, 'keep', '{}', ?)",
            (user_id, str(referenced)),
        )

    removed = jobs_svc.prune_batch_inputs(settings)
    assert removed == 2
    assert referenced.exists()          # referenced manifest dir kept
    assert not orphan.exists()          # orphaned manifest dir removed
    assert fresh_upload.exists()        # young staging dir kept
    assert not stale_upload.exists()    # stale unreferenced staging removed
