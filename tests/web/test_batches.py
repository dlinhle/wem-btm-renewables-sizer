"""Batch service: membership, manifest snapshots, per-site standing data in runs."""

from __future__ import annotations

import json

import pytest

from wem_solar_bess_optimiser.web import batches as batches_svc
from wem_solar_bess_optimiser.web import jobs as jobs_svc
from wem_solar_bess_optimiser.web import sites as sites_svc
from wem_solar_bess_optimiser.web import uploads as uploads_svc
from wem_solar_bess_optimiser.web.batches import BatchError
from wem_solar_bess_optimiser.web.db import connect, query_one

from conftest import CSV_FIXTURE


def _user(settings, username="alice"):
    with connect(settings.db_path) as conn:
        return query_one(conn, "SELECT * FROM users WHERE username=?", (username,))


def _make_site(settings, user, name, **standing) -> int:
    upload_id, _ = uploads_svc.save_upload(settings, "load.csv", CSV_FIXTURE.read_bytes())
    return sites_svc.create_site(
        settings, user_id=user["id"], name=name, upload_id=upload_id,
        standing=sites_svc.standing_from_form(**standing),
    )


def test_create_batch_and_membership(settings, seeded_users):
    alice = _user(settings)
    s1 = _make_site(settings, alice, "One")
    s2 = _make_site(settings, alice, "Two")
    batch_id = batches_svc.create_batch(settings, user=alice, name="Pair", site_ids=[s1, s2])
    members = batches_svc.batch_members(settings, batch_id)
    assert [m["name"] for m in members] == ["One", "Two"]

    s3 = _make_site(settings, alice, "Three")
    batches_svc.add_sites(settings, batch_id, [s3], alice)
    assert len(batches_svc.batch_members(settings, batch_id)) == 3
    batches_svc.remove_site(settings, batch_id, s2)
    assert [m["name"] for m in batches_svc.batch_members(settings, batch_id)] == ["One", "Three"]


def test_batch_ownership_enforced(settings, seeded_users):
    alice = _user(settings, "alice")
    admin = _user(settings, "admin")
    admin_site = _make_site(settings, admin, "Admin site")
    with pytest.raises(BatchError, match="own sites"):
        batches_svc.create_batch(settings, user=alice, name="X", site_ids=[admin_site])
    # admin may group anyone's sites
    alice_site = _make_site(settings, alice, "Alice site")
    batch_id = batches_svc.create_batch(
        settings, user=admin, name="Mixed", site_ids=[admin_site, alice_site]
    )
    assert len(batches_svc.batch_members(settings, batch_id)) == 2


def test_write_manifest_snapshot(settings, seeded_users):
    alice = _user(settings)
    s1 = _make_site(settings, alice, "Depot A", voltage="LV", power_factor=0.9)
    s2 = _make_site(settings, alice, "Depot A!", voltage="HV", power_factor=0.8,
                    tni="XYZ1", distance_km=2.0, cmd_kva="400")
    batch_id = batches_svc.create_batch(settings, user=alice, name="Snap", site_ids=[s1, s2])
    batch = batches_svc.get_batch(settings, batch_id, alice)

    manifest_dir = batches_svc.write_manifest(settings, batch=batch)
    manifest = json.loads((manifest_dir / "manifest.json").read_text(encoding="utf-8"))

    assert manifest["batch_id"] == batch_id
    projects = manifest["projects"]
    assert len(projects) == 2
    # Same sanitised name → deduped output folders
    names = [p["name"] for p in projects]
    assert len(set(names)) == 2 and names[0] == "Depot-A"
    # Standing data snapshotted per site with SiteStandingData field names
    by_site = {p["site_id"]: p for p in projects}
    assert by_site[s1]["standing"]["voltage"] == "LV"
    assert by_site[s2]["standing"]["voltage"] == "HV"
    assert by_site[s2]["standing"]["assumed_power_factor"] == 0.8
    assert by_site[s2]["standing"]["tni"] == "XYZ1"
    assert by_site[s2]["standing"]["cmd_kVA"] == 400.0
    # Load paths reference the durable site dirs (no copies)
    for sid in (s1, s2):
        assert str(sites_svc.site_dir(settings, sid)) in by_site[sid]["load_path"]

    with pytest.raises(BatchError, match="no sites"):
        empty = batches_svc.create_batch(settings, user=alice, name="Empty", site_ids=[])
        batches_svc.write_manifest(
            settings, batch=batches_svc.get_batch(settings, empty, alice)
        )


@pytest.mark.slow
def test_batch_sizing_run_uses_per_site_standing(settings, seeded_users):
    """The headline behaviour: each site in a batch is sized under its OWN
    standing data — verified from each project's exported assumptions.json."""
    alice = _user(settings)
    s_lv = _make_site(settings, alice, "LV Site", voltage="LV", power_factor=0.9)
    s_hv = _make_site(settings, alice, "HV Site", voltage="HV", power_factor=0.8)
    batch_id = batches_svc.create_batch(
        settings, user=alice, name="Standing", site_ids=[s_lv, s_hv]
    )
    batch = batches_svc.get_batch(settings, batch_id, alice)
    manifest_dir = batches_svc.write_manifest(settings, batch=batch)

    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir, batch_id) VALUES ('sizing','batch',?,?,'running',?,?,?)",
            (
                alice["id"], "standing batch",
                json.dumps({
                    "solar_kw_range": [0, 50, 50],
                    "bess_kwh_range": [0, 50, 50],
                    "dispatch": "rule",
                    "auto_range": False,
                    "per_cell_tariff": False,
                }),
                str(manifest_dir), batch_id,
            ),
        )
        job_id = cur.lastrowid

    jobs_svc.execute_job(settings, job_id)

    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
    assert job["status"] == "succeeded", job["error"]

    from pathlib import Path

    result = json.loads(job["result_json"])
    assert len(result["projects"]) == 2
    assert all(p["success"] for p in result["projects"])
    standing_seen = {}
    for p in result["projects"]:
        data = json.loads(
            (Path(p["output_dir"]) / "assumptions.json").read_text(encoding="utf-8")
        )
        standing_seen[p["name"]] = data["site"]
    assert standing_seen["LV-Site"]["voltage"] == "LV"
    assert standing_seen["HV-Site"]["voltage"] == "HV"
    assert standing_seen["HV-Site"]["assumed_power_factor"] == 0.8


def test_batch_tariff_run_from_manifest(settings, seeded_users):
    alice = _user(settings)
    s1 = _make_site(settings, alice, "T One", voltage="LV")
    s2 = _make_site(settings, alice, "T Two", voltage="HV")
    batch_id = batches_svc.create_batch(settings, user=alice, name="Tariffs", site_ids=[s1, s2])
    batch = batches_svc.get_batch(settings, batch_id, alice)
    manifest_dir = batches_svc.write_manifest(settings, batch=batch)

    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir, batch_id) VALUES ('tariff','batch',?,?,'running',?,?,?)",
            (
                alice["id"], "tariff batch",
                json.dumps({"voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
                            "distance_km": 0.0, "cmd_kva": None, "fy_end": None,
                            "include_rt5_rt6": True, "exclude_demand_tariffs": False}),
                str(manifest_dir), batch_id,
            ),
        )
        job_id = cur.lastrowid

    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
    assert job["status"] == "succeeded", job["error"]
    result = json.loads(job["result_json"])
    assert {p["project"] for p in result["projects"]} == {"T-One", "T-Two"}
    assert all(p["ok"] for p in result["projects"])
    out = settings.tariff_dir / str(job_id)
    assert (out / "T-One" / "report.html").exists()
    assert (out / "T-Two" / "report.html").exists()


def test_deleted_site_fails_in_isolation(settings, seeded_users):
    """A site deleted between manifest write and execution errors alone."""
    alice = _user(settings)
    s1 = _make_site(settings, alice, "Keeper")
    s2 = _make_site(settings, alice, "Goner")
    batch_id = batches_svc.create_batch(settings, user=alice, name="Iso", site_ids=[s1, s2])
    batch = batches_svc.get_batch(settings, batch_id, alice)
    manifest_dir = batches_svc.write_manifest(settings, batch=batch)
    batches_svc.remove_site(settings, batch_id, s2)
    sites_svc.delete_site(settings, s2)

    with connect(settings.db_path) as conn:
        cur = conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir, batch_id) VALUES ('tariff','batch',?,?,'running',?,?,?)",
            (
                alice["id"], "iso batch",
                json.dumps({"voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
                            "distance_km": 0.0, "cmd_kva": None, "fy_end": None,
                            "include_rt5_rt6": True, "exclude_demand_tariffs": False}),
                str(manifest_dir), batch_id,
            ),
        )
        job_id = cur.lastrowid

    jobs_svc.execute_job(settings, job_id)
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT * FROM jobs WHERE id=?", (job_id,))
    assert job["status"] == "succeeded", job["error"]
    result = json.loads(job["result_json"])
    by_name = {p["project"]: p for p in result["projects"]}
    assert by_name["Keeper"]["ok"] is True
    assert by_name["Goner"]["ok"] is False and by_name["Goner"]["error"]
