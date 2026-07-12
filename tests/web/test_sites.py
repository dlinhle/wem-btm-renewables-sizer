"""Site service + routes: create, bulk import, edit, guards, ownership."""

from __future__ import annotations

import json

import pytest

from wem_solar_bess_optimiser.web import sites as sites_svc
from wem_solar_bess_optimiser.web import uploads as uploads_svc
from wem_solar_bess_optimiser.web.db import connect, query_one
from wem_solar_bess_optimiser.web.sites import SiteError

from conftest import CSV_FIXTURE, NEM12_FIXTURE


def _user(settings, username="alice"):
    with connect(settings.db_path) as conn:
        return query_one(conn, "SELECT * FROM users WHERE username=?", (username,))


def _stage(settings, fixture=CSV_FIXTURE, filename="load.csv") -> str:
    upload_id, _ = uploads_svc.save_upload(settings, filename, fixture.read_bytes())
    return upload_id


def _create(settings, user, name="Test Site", **standing_overrides) -> int:
    standing = sites_svc.standing_from_form(**standing_overrides)
    return sites_svc.create_site(
        settings, user_id=user["id"], name=name,
        upload_id=_stage(settings), standing=standing,
    )


def test_create_site_persists_row_and_single_file_dir(settings, seeded_users):
    alice = _user(settings)
    site_id = _create(settings, alice, name="Acme Depot", voltage="HV",
                      power_factor=0.85, tni="ABCD", distance_km=1.5, cmd_kva="250")
    site = sites_svc.get_site(settings, site_id, alice)
    assert site["name"] == "Acme Depot"
    assert site["voltage"] == "HV"
    assert site["power_factor"] == 0.85
    assert site["tni"] == "ABCD"
    assert site["distance_to_substation_km"] == 1.5
    assert site["cmd_kva"] == 250.0
    assert site["source_type"] == "CSV"
    assert site["annual_mwh"] and site["period_start"] and site["period_end"]
    files = list(sites_svc.site_dir(settings, site_id).iterdir())
    assert len(files) == 1 and files[0].name == site["load_filename"]
    # staging dir consumed
    assert not list(settings.uploads_dir.iterdir())


def test_create_site_surfaces_nem12_parse_errors(settings, seeded_users):
    """Import validates the load the same way a run would: the short NEM12
    fixture is rejected with the coverage error, and its NMIs are listed
    for disambiguation before that."""
    alice = _user(settings)
    upload_id = _stage(settings, NEM12_FIXTURE, "meter.dat")
    preview = uploads_svc.preview_load(settings, upload_id)
    assert preview.source_type == "NEM12"
    assert preview.nmis  # NMI discovery works on NEM12 uploads
    with pytest.raises(SiteError, match="12 months"):
        sites_svc.create_site(
            settings, user_id=alice["id"], name="NEM12 site",
            upload_id=upload_id, nmi=preview.nmis[0],
            standing=sites_svc.standing_from_form(),
        )
    # nothing persisted on failure
    with connect(settings.db_path) as conn:
        assert query_one(conn, "SELECT COUNT(*) AS c FROM sites")["c"] == 0


def test_create_site_stores_nmi_from_preview(settings, seeded_users, monkeypatch):
    """When the load parses, the previewed NMI is persisted on the site."""
    alice = _user(settings)
    upload_id = _stage(settings)
    real_preview = uploads_svc.preview_load

    def fake_preview(settings_, upload_id_, nmi=None):
        p = real_preview(settings_, upload_id_, nmi=nmi)
        p.nmi = "80010000001"
        return p

    monkeypatch.setattr(sites_svc.uploads_svc, "preview_load", fake_preview)
    site_id = sites_svc.create_site(
        settings, user_id=alice["id"], name="NMI site",
        upload_id=upload_id, nmi=None, standing=sites_svc.standing_from_form(),
    )
    assert sites_svc.get_site(settings, site_id, alice)["nmi"] == "80010000001"


def test_ownership_enforced(settings, seeded_users):
    alice = _user(settings, "alice")
    admin = _user(settings, "admin")
    site_id = _create(settings, admin, name="Admin's site")
    # admin sees own; alice must not
    assert sites_svc.get_site(settings, site_id, admin)["name"] == "Admin's site"
    with pytest.raises(SiteError):
        sites_svc.get_site(settings, site_id, alice)
    # admin can see alice's
    alice_site = _create(settings, alice, name="Alice's site")
    assert sites_svc.get_site(settings, alice_site, admin)["name"] == "Alice's site"


def test_update_site_standing(settings, seeded_users):
    alice = _user(settings)
    site_id = _create(settings, alice)
    sites_svc.update_site(
        settings, site_id, name="Renamed",
        standing=sites_svc.standing_from_form(voltage="HV", power_factor=0.8),
    )
    site = sites_svc.get_site(settings, site_id, alice)
    assert site["name"] == "Renamed" and site["voltage"] == "HV"
    assert site["updated_at"]


def test_delete_guards(settings, seeded_users):
    from wem_solar_bess_optimiser.web import batches as batches_svc

    alice = _user(settings)
    site_id = _create(settings, alice)
    batch_id = batches_svc.create_batch(
        settings, user=alice, name="B", site_ids=[site_id]
    )
    with pytest.raises(SiteError, match="batch"):
        sites_svc.delete_site(settings, site_id)
    batches_svc.remove_site(settings, batch_id, site_id)

    with connect(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, status, params_json, "
            "input_dir, site_id) VALUES ('sizing','single',?,'r','queued','{}','x',?)",
            (alice["id"], site_id),
        )
        job_id = conn.execute("SELECT last_insert_rowid()").fetchone()[0]
    with pytest.raises(SiteError, match="active run"):
        sites_svc.delete_site(settings, site_id)

    with connect(settings.db_path) as conn:
        conn.execute("UPDATE jobs SET status='succeeded' WHERE id=?", (job_id,))
    sites_svc.delete_site(settings, site_id)
    assert not sites_svc.site_dir(settings, site_id).exists()
    with connect(settings.db_path) as conn:
        job = query_one(conn, "SELECT site_id FROM jobs WHERE id=?", (job_id,))
    assert job["site_id"] is None  # ON DELETE SET NULL keeps history


def test_bulk_create_sites(settings, seeded_users):
    alice = _user(settings)
    upload_id, _root = uploads_svc.save_batch_upload(
        settings,
        [("north.csv", CSV_FIXTURE.read_bytes()), ("south.csv", CSV_FIXTURE.read_bytes())],
    )
    created, errors = sites_svc.bulk_create_sites(
        settings, user_id=alice["id"], upload_id=upload_id,
        names={"north": "North Warehouse", "south": ""},
    )
    assert errors == []
    assert len(created) == 2
    names = {sites_svc.get_site(settings, sid, alice)["name"] for sid in created}
    assert names == {"North Warehouse", "south"}
    for sid in created:
        assert len(list(sites_svc.site_dir(settings, sid).iterdir())) == 1


def test_site_create_via_ui(user_client):
    up = user_client.post(
        "/upload/single",
        files={"file": ("load.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
        data={"form_id": "site-form"},
    )
    assert up.status_code == 200
    upload_id = up.text.split('name="upload_id" value="')[1].split('"')[0]
    resp = user_client.post(
        "/sites",
        data={"name": "UI Site", "upload_id": upload_id, "nmi": "",
              "voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
              "distance_km": 0.0, "cmd_kva": ""},
    )
    assert resp.status_code == 303
    site_url = resp.headers["location"]
    page = user_client.get(site_url, headers={"accept": "text/html"})
    assert "UI Site" in page.text
    listing = user_client.get("/sites", headers={"accept": "text/html"})
    assert "UI Site" in listing.text


def test_bulk_import_via_ui_creates_batch(user_client):
    up = user_client.post(
        "/upload/batch",
        files=[
            ("files", ("a.csv", CSV_FIXTURE.read_bytes(), "text/csv")),
            ("files", ("b.csv", CSV_FIXTURE.read_bytes(), "text/csv")),
        ],
    )
    assert up.status_code == 200
    upload_id = up.text.split('name="upload_id" value="')[1].split('"')[0]
    resp = user_client.post(
        "/sites/import",
        data={"upload_id": upload_id, "batch_name": "Imported batch",
              "project": ["a", "b"], "site_name": ["Site A", "Site B"]},
    )
    assert resp.status_code == 303
    assert resp.headers["location"].startswith("/batches/")
    page = user_client.get(resp.headers["location"], headers={"accept": "text/html"})
    assert "Site A" in page.text and "Site B" in page.text
