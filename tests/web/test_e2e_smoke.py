"""End-to-end through the site-first UI: import a Site, run it, download ZIP."""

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


def _create_site(client, name: str) -> int:
    up = client.post(
        "/upload/single",
        files={"file": ("load.csv", CSV_FIXTURE.read_bytes(), "text/csv")},
        data={"form_id": "site-form"},
    )
    assert up.status_code == 200
    upload_id = up.text.split('name="upload_id" value="')[1].split('"')[0]
    resp = client.post(
        "/sites",
        data={"name": name, "upload_id": upload_id, "nmi": "",
              "voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
              "distance_km": 0.0, "cmd_kva": ""},
    )
    assert resp.status_code == 303, resp.text
    return int(resp.headers["location"].rsplit("/", 1)[1])


@pytest.mark.slow
def test_sizing_single_via_ui(user_client):
    site_id = _create_site(user_client, "E2E Site")
    resp = user_client.post(
        f"/sites/{site_id}/run/sizing",
        data={
            "name": "e2e run",
            "solar_min": 0, "solar_max": 50, "solar_step": 50,
            "bess_min": 0, "bess_max": 50, "bess_step": 50,
            "dispatch": "rule", "voltage": "LV", "power_factor": 0.9,
            "tni": "WMUR", "distance_km": 0.0, "cmd_kva": "",
            "project_life_years": 20, "tariff": "", "solar_azimuth_deg": 0,
            "auto_range": "false", "coarse_refine": "false",
            "per_cell_tariff": "false",
            "exclude_demand_tariffs": "false", "include_rt5_rt6": "true",
            "grid_import_cost_multiplier": 1.0, "capex_bess_per_kwh": "",
            "stc_install": "", "overrides_yaml": "",
        },
    )
    assert resp.status_code == 303, resp.text
    job_id = int(resp.headers["location"].rsplit("/", 1)[1])

    status = _wait_for_terminal(user_client, job_id)
    assert status == "succeeded"

    page = user_client.get(f"/jobs/{job_id}", headers={"accept": "text/html"})
    assert "Best configuration" in page.text
    assert "E2E Site" in page.text  # provenance link back to the site

    report = user_client.get(f"/jobs/{job_id}/files/report.html")
    assert report.status_code == 200

    zip_resp = user_client.get(f"/jobs/{job_id}/download.zip")
    assert zip_resp.status_code == 200
    assert len(zip_resp.content) > 10_000

    # The site page lists the run
    site_page = user_client.get(f"/sites/{site_id}", headers={"accept": "text/html"})
    assert "e2e run" in site_page.text


@pytest.mark.slow
def test_tariff_single_via_ui(user_client):
    site_id = _create_site(user_client, "E2E Tariff Site")
    resp = user_client.post(
        f"/sites/{site_id}/run/tariff",
        data={
            "name": "e2e tariff",
            "voltage": "LV", "power_factor": 0.9, "tni": "WMUR",
            "distance_km": 0.0, "cmd_kva": "", "fy_end": "",
            "include_rt5_rt6": "true", "exclude_demand_tariffs": "false",
        },
    )
    assert resp.status_code == 303, resp.text
    job_id = int(resp.headers["location"].rsplit("/", 1)[1])
    status = _wait_for_terminal(user_client, job_id, timeout=60)
    assert status == "succeeded"
    page = user_client.get(f"/jobs/{job_id}", headers={"accept": "text/html"})
    assert "Cheapest eligible tariff" in page.text


@pytest.mark.slow
def test_batch_sizing_via_ui(user_client):
    """Create two sites, batch them, run batch sizing through the UI."""
    s1 = _create_site(user_client, "Batch Site A")
    s2 = _create_site(user_client, "Batch Site B")
    resp = user_client.post(
        "/batches",
        data={"name": "E2E batch", "site_ids": [str(s1), str(s2)]},
    )
    assert resp.status_code == 303, resp.text
    batch_id = int(resp.headers["location"].rsplit("/", 1)[1])

    resp = user_client.post(
        f"/batches/{batch_id}/run/sizing",
        data={
            "name": "e2e batch run",
            "solar_min": 0, "solar_max": 50, "solar_step": 50,
            "bess_min": 0, "bess_max": 50, "bess_step": 50,
            "dispatch": "rule", "project_life_years": 20,
            "auto_range": "false", "coarse_refine": "false",
            "per_cell_tariff": "false",
            "exclude_demand_tariffs": "false", "include_rt5_rt6": "true",
            "grid_import_cost_multiplier": 1.0, "capex_bess_per_kwh": "",
            "stc_install": "", "overrides_yaml": "",
        },
    )
    assert resp.status_code == 303, resp.text
    job_id = int(resp.headers["location"].rsplit("/", 1)[1])

    status = _wait_for_terminal(user_client, job_id, timeout=300)
    assert status == "succeeded"

    page = user_client.get(f"/jobs/{job_id}", headers={"accept": "text/html"})
    assert "Batch-Site-A" in page.text and "Batch-Site-B" in page.text
    assert "Cross-site summary" in page.text
