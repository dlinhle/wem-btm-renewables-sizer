"""Auth: login/logout, gating, roles, user management."""

from __future__ import annotations

from conftest import login


def test_pages_require_login(client):
    for path in ("/", "/jobs", "/sites", "/sites/new", "/batches", "/assumptions"):
        resp = client.get(path, headers={"accept": "text/html"})
        assert resp.status_code == 303, path
        assert resp.headers["location"].startswith("/login")


def test_legacy_new_routes_redirect(client):
    # Old function-first pages moved permanently into the site-first flow.
    for path, target in (("/new/sizing", "/sites"), ("/new/tariff", "/sites"),
                         ("/new/sizing-batch", "/sites/import")):
        resp = client.get(path, headers={"accept": "text/html"})
        assert resp.status_code == 301, path
        assert resp.headers["location"] == target


def test_login_bad_password(client):
    resp = client.post(
        "/login", data={"username": "admin", "password": "wrong", "next": "/"}
    )
    assert resp.status_code == 200
    assert "Invalid username or password" in resp.text


def test_login_logout_roundtrip(client, seeded_users):
    login(client, "alice", seeded_users["alice"])
    resp = client.get("/", headers={"accept": "text/html"})
    assert resp.status_code == 200
    assert "alice" in resp.text
    resp = client.post("/logout")
    assert resp.status_code == 303
    resp = client.get("/", headers={"accept": "text/html"})
    assert resp.status_code == 303


def test_open_redirect_blocked(client, seeded_users):
    resp = client.post(
        "/login",
        data={"username": "alice", "password": seeded_users["alice"],
              "next": "//evil.example.com/"},
    )
    assert resp.status_code == 303
    assert resp.headers["location"] == "/"


def test_admin_pages_forbidden_for_user(user_client):
    resp = user_client.get("/admin/users", headers={"accept": "text/html"})
    assert resp.status_code == 403


def test_admin_can_create_and_disable_user(admin_client, settings):
    resp = admin_client.post(
        "/admin/users", data={"username": "bob", "password": "bobpw", "role": "user"}
    )
    assert resp.status_code == 303
    page = admin_client.get("/admin/users", headers={"accept": "text/html"})
    assert "bob" in page.text

    from wem_solar_bess_optimiser.web.db import connect, query_one

    with connect(settings.db_path) as conn:
        bob = query_one(conn, "SELECT * FROM users WHERE username='bob'")
    resp = admin_client.post(f"/admin/users/{bob['id']}/toggle-disabled")
    assert resp.status_code == 303
    with connect(settings.db_path) as conn:
        bob = query_one(conn, "SELECT * FROM users WHERE username='bob'")
    assert bob["disabled"] == 1


def test_disabled_user_cannot_login(admin_client, client, settings, seeded_users):
    from wem_solar_bess_optimiser.web.db import connect, query_one

    with connect(settings.db_path) as conn:
        alice = query_one(conn, "SELECT * FROM users WHERE username='alice'")
    admin_client.post(f"/admin/users/{alice['id']}/toggle-disabled")
    resp = client.post(
        "/login", data={"username": "alice", "password": seeded_users["alice"], "next": "/"}
    )
    assert resp.status_code == 200
    assert "Invalid username or password" in resp.text


def test_duplicate_username_rejected(admin_client):
    resp = admin_client.post(
        "/admin/users", data={"username": "alice", "password": "x", "role": "user"}
    )
    assert resp.status_code == 303
    assert "error" in resp.headers["location"]
