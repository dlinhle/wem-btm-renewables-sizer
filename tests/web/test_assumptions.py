"""Assumption versions: seed, validate, save, activate, per-run pinning."""

from __future__ import annotations

from wem_solar_bess_optimiser.web import assumptions as assumptions_svc
from wem_solar_bess_optimiser.web.db import connect, query_one


def test_seed_creates_active_v1(client, settings):
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
    assert active is not None and active["id"] == 1
    assert (settings.assumptions_dir / "v1.yaml").exists()


def test_validate_rejects_bad_yaml():
    result = assumptions_svc.validate_yaml("not: [valid")
    assert not result.ok
    result = assumptions_svc.validate_yaml("schema_version: 999\n")
    assert not result.ok


def test_validate_accepts_template(settings):
    from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML
    from pathlib import Path

    text = Path(DEFAULT_COST_STACK_YAML).read_text(encoding="utf-8")
    result = assumptions_svc.validate_yaml(text)
    assert result.ok, result.error
    assert "energy mode" in result.summary


def test_save_and_activate_new_version(admin_client, settings):
    from pathlib import Path
    from wem_solar_bess_optimiser.api import DEFAULT_COST_STACK_YAML

    text = Path(DEFAULT_COST_STACK_YAML).read_text(encoding="utf-8")
    resp = admin_client.post(
        "/assumptions",
        data={"yaml_text": text, "comment": "test v2",
              "base_version_id": 1, "activate": "true"},
    )
    assert resp.status_code == 303
    with connect(settings.db_path) as conn:
        active = assumptions_svc.active_version(conn)
        n = query_one(conn, "SELECT COUNT(*) AS n FROM assumption_versions")["n"]
    assert n == 2 and active["id"] == 2
    assert (settings.assumptions_dir / "v2.yaml").exists()


def test_save_invalid_yaml_rerenders_editor(admin_client, settings):
    resp = admin_client.post(
        "/assumptions",
        data={"yaml_text": "schema_version: 1\nnonsense: true",
              "comment": "bad", "base_version_id": 1, "activate": "false"},
    )
    assert resp.status_code == 200
    assert "Invalid" in resp.text
    with connect(settings.db_path) as conn:
        n = query_one(conn, "SELECT COUNT(*) AS n FROM assumption_versions")["n"]
    assert n == 1


def test_user_cannot_edit_assumptions(user_client):
    resp = user_client.post(
        "/assumptions",
        data={"yaml_text": "x: 1", "comment": "", "base_version_id": 1,
              "activate": "false"},
    )
    assert resp.status_code == 403


def test_user_can_view_assumptions(user_client):
    resp = user_client.get("/assumptions", headers={"accept": "text/html"})
    assert resp.status_code == 200
    resp = user_client.get("/assumptions/1", headers={"accept": "text/html"})
    assert resp.status_code == 200
