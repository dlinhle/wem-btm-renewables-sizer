"""Upload previews, NMI listing, zip-slip and path traversal defenses."""

from __future__ import annotations

import io
import zipfile

import pytest

from wem_solar_bess_optimiser.web import uploads as uploads_svc
from wem_solar_bess_optimiser.web.uploads import UploadError

from conftest import CSV_FIXTURE, NEM12_FIXTURE


def test_upload_csv_preview(user_client):
    resp = user_client.post(
        "/upload/single",
        files={"file": ("load.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
    )
    assert resp.status_code == 200
    assert "MWh over" in resp.text
    assert "upload_id" in resp.text


def test_upload_nem12_surfaces_coverage_error(user_client):
    """The sample NEM12 has <12 months — the preview must surface that early."""
    resp = user_client.post(
        "/upload/single",
        files={"file": ("sample.dat", NEM12_FIXTURE.read_bytes(), "text/plain")},
    )
    assert resp.status_code == 200
    assert "12 months" in resp.text
    assert "upload_id" in resp.text


def test_upload_rejects_unknown_extension(user_client):
    resp = user_client.post(
        "/upload/single", files={"file": ("evil.exe", b"MZ", "application/x-msdownload")}
    )
    assert resp.status_code == 200
    assert "Unsupported file type" in resp.text


def test_list_nmis_direct():
    nmis = uploads_svc.list_nmis(NEM12_FIXTURE)
    assert nmis, "NEM12 fixture should contain at least one NMI"


def test_resolve_upload_rejects_traversal(settings):
    with pytest.raises(UploadError):
        uploads_svc.resolve_upload(settings, "../../etc")
    with pytest.raises(UploadError):
        uploads_svc.resolve_upload(settings, "deadbeef")


def test_zip_slip_rejected(settings):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("../escape.csv", "Interval_Start,kWh\n")
    with pytest.raises(UploadError):
        uploads_svc.save_batch_upload(settings, [("evil.zip", buf.getvalue())])


def test_batch_zip_of_projects(settings):
    buf = io.BytesIO()
    csv_bytes = CSV_FIXTURE.read_bytes()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("site_a/load.csv", csv_bytes)
        zf.writestr("site_b/load.csv", csv_bytes)
    upload_id, root = uploads_svc.save_batch_upload(settings, [("batch.zip", buf.getvalue())])
    projects = uploads_svc.batch_projects(settings, upload_id)
    assert [name for name, _ in projects] == ["site_a", "site_b"]


def test_batch_loose_files(settings):
    csv_bytes = CSV_FIXTURE.read_bytes()
    upload_id, root = uploads_svc.save_batch_upload(
        settings, [("Depot One.csv", csv_bytes), ("depot_two.csv", csv_bytes)]
    )
    projects = uploads_svc.batch_projects(settings, upload_id)
    assert len(projects) == 2


def test_file_route_blocks_traversal(user_client, settings):
    """A job with output can't be used to read outside its output dir."""
    from wem_solar_bess_optimiser.web.db import connect

    out = settings.runs_dir / "999"
    out.mkdir(parents=True)
    (out / "report.html").write_text("<html>ok</html>", encoding="utf-8")
    secret = settings.data_dir / "secret.txt"
    secret.write_text("secret", encoding="utf-8")
    with connect(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO jobs (id, function, kind, user_id, name, status, params_json, "
            "input_dir, output_dir) VALUES (999, 'sizing', 'single', "
            "(SELECT id FROM users WHERE username='alice'), 'x', 'succeeded', '{}', ?, ?)",
            (str(settings.uploads_dir), str(out)),
        )
    ok = user_client.get("/jobs/999/files/report.html")
    assert ok.status_code == 200
    bad = user_client.get("/jobs/999/files/..%2fsecret.txt")
    assert bad.status_code in (403, 404)
    bad = user_client.get("/jobs/999/files/../secret.txt")
    assert bad.status_code in (403, 404)


def test_other_users_job_hidden(admin_client, user_client, settings):
    from wem_solar_bess_optimiser.web.db import connect

    with connect(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO jobs (id, function, kind, user_id, name, status, params_json, "
            "input_dir) VALUES (500, 'sizing', 'single', "
            "(SELECT id FROM users WHERE username='admin'), 'admins job', 'queued', '{}', 'x')",
        )
    resp = user_client.get("/jobs/500", headers={"accept": "text/html"})
    assert resp.status_code == 403
    resp = admin_client.get("/jobs/500", headers={"accept": "text/html"})
    assert resp.status_code == 200
