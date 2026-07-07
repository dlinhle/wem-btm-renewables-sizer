"""End-to-end: submit through the UI, real worker thread executes, download ZIP."""

from __future__ import annotations

import time

import pytest

from conftest import CSV_FIXTURE


def _wait_for_terminal(client, job_id: int, timeout: float = 180.0) -> str:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        resp = client.get(f"/jobs/{job_id}/progress", headers={"accept": "text/html"})
        assert resp.status_code == 200
        for status in ("succeeded", "failed", "cancelled"):
            if f'badge {status}' in resp.text:
                return status
        time.sleep(0.5)
    raise TimeoutError("job did not finish in time")


@pytest.mark.slow
def test_sizing_single_via_ui(user_client):
    up = user_client.post(
        "/upload/single",
        files={"file": ("load.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
    )
    assert up.status_code == 200
    upload_id = up.text.split('name="upload_id" value="')[1].split('"')[0]

    resp = user_client.post(
        "/jobs/sizing/single",
        data={
            "upload_id": upload_id, "nmi": "", "name": "e2e run",
            "solar_min": 0, "solar_max": 50, "solar_step": 50,
            "bess_min": 0, "bess_max": 50, "bess_step": 50,
            "dispatch": "rule", "voltage": "LV", "power_factor": 0.9,
            "project_life_years": 20, "tariff": "", "solar_azimuth_deg": 0,
            "auto_range": "false", "coarse_refine": "false",
            "per_cell_tariff": "false",
            "exclude_demand_tariffs": "false", "include_rt5_rt6": "true",
            "grid_import_cost_multiplier": 1.0, "capex_bess_per_kwh": "",
            "stc_install": "", "overrides_yaml": "",
        },
    )
    assert resp.status_code == 303
    job_id = int(resp.headers["location"].rsplit("/", 1)[1])

    status = _wait_for_terminal(user_client, job_id)
    assert status == "succeeded"

    page = user_client.get(f"/jobs/{job_id}", headers={"accept": "text/html"})
    assert "Best configuration" in page.text

    report = user_client.get(f"/jobs/{job_id}/files/report.html")
    assert report.status_code == 200

    zip_resp = user_client.get(f"/jobs/{job_id}/download.zip")
    assert zip_resp.status_code == 200
    assert len(zip_resp.content) > 10_000


@pytest.mark.slow
def test_tariff_single_via_ui(user_client):
    up = user_client.post(
        "/upload/single",
        files={"file": ("load.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
    )
    upload_id = up.text.split('name="upload_id" value="')[1].split('"')[0]
    resp = user_client.post(
        "/jobs/tariff/single",
        data={
            "upload_id": upload_id, "nmi": "", "name": "e2e tariff",
            "voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
            "distance_km": 0.0, "cmd_kva": "", "fy_end": "",
            "include_rt5_rt6": "true", "exclude_demand_tariffs": "false",
        },
    )
    assert resp.status_code == 303
    job_id = int(resp.headers["location"].rsplit("/", 1)[1])
    status = _wait_for_terminal(user_client, job_id, timeout=60)
    assert status == "succeeded"
    page = user_client.get(f"/jobs/{job_id}", headers={"accept": "text/html"})
    assert "Cheapest eligible tariff" in page.text
