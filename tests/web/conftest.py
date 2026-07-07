"""Fixtures for web app tests: tmp DATA_DIR, fresh DB, authed clients."""

from __future__ import annotations

from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from wem_solar_bess_optimiser.web.app import create_app
from wem_solar_bess_optimiser.web.auth import hash_password
from wem_solar_bess_optimiser.web.config import Settings
from wem_solar_bess_optimiser.web.db import connect, init_schema

ROOT = Path(__file__).resolve().parents[2]
FIXTURES = ROOT / "tests" / "fixtures"
CSV_FIXTURE = FIXTURES / "sample_load_12mo.csv"
NEM12_FIXTURE = FIXTURES / "nem12_sample.dat"


@pytest.fixture()
def settings(tmp_path) -> Settings:
    s = Settings(
        data_dir=tmp_path / "data",
        secret_key="test-secret",
        sweep_workers=1,
        cookie_secure=False,
    )
    s.ensure_dirs()
    init_schema(s.db_path)
    return s


@pytest.fixture()
def seeded_users(settings) -> dict[str, str]:
    with connect(settings.db_path) as conn:
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'admin')",
            ("admin", hash_password("adminpw")),
        )
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES (?, ?, 'user')",
            ("alice", hash_password("alicepw")),
        )
    return {"admin": "adminpw", "alice": "alicepw"}


@pytest.fixture()
def client(settings, seeded_users):
    app = create_app(settings)
    with TestClient(app, follow_redirects=False) as c:
        yield c


def login(client: TestClient, username: str, password: str) -> None:
    resp = client.post(
        "/login", data={"username": username, "password": password, "next": "/"}
    )
    assert resp.status_code == 303, resp.text


@pytest.fixture()
def admin_client(client, seeded_users):
    login(client, "admin", seeded_users["admin"])
    return client


@pytest.fixture()
def user_client(settings, seeded_users):
    app = create_app(settings)
    with TestClient(app, follow_redirects=False) as c:
        login(c, "alice", seeded_users["alice"])
        yield c
