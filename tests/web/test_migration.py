"""Schema v1 → v2 migration: additive, idempotent, preserves rows."""

from __future__ import annotations

from wem_solar_bess_optimiser.web.db import SCHEMA_VERSION, connect, init_schema

# The v1 schema as shipped (before sites/batches existed).
_V1_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','user')),
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);
CREATE TABLE IF NOT EXISTS jobs (
    id INTEGER PRIMARY KEY,
    function TEXT NOT NULL CHECK(function IN ('sizing','tariff')),
    kind TEXT NOT NULL CHECK(kind IN ('single','batch')),
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    status TEXT NOT NULL DEFAULT 'queued'
        CHECK(status IN ('queued','running','succeeded','failed','cancelled')),
    cancel_requested INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    started_at TEXT,
    finished_at TEXT,
    params_json TEXT NOT NULL,
    assumptions_version_id INTEGER,
    overrides_yaml TEXT,
    input_dir TEXT NOT NULL,
    nmi TEXT,
    output_dir TEXT,
    progress_stage TEXT,
    progress_msg TEXT,
    progress_pct REAL,
    progress_updated_at TEXT,
    result_json TEXT,
    error TEXT
);
"""


def _table_names(conn) -> set[str]:
    return {
        r["name"]
        for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")
    }


def _job_columns(conn) -> set[str]:
    return {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}


def test_v1_to_v2_migration_preserves_rows(tmp_path):
    db_path = tmp_path / "app.db"
    with connect(db_path) as conn:
        conn.executescript(_V1_SCHEMA)
        conn.execute("PRAGMA user_version = 1")
        conn.execute(
            "INSERT INTO users (username, password_hash, role) VALUES ('a', 'x', 'user')"
        )
        conn.execute(
            "INSERT INTO jobs (function, kind, user_id, name, params_json, input_dir) "
            "VALUES ('sizing', 'single', 1, 'legacy run', '{}', '/tmp/x')"
        )

    init_schema(db_path)

    with connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
        assert {"sites", "batches", "batch_sites"} <= _table_names(conn)
        cols = _job_columns(conn)
        assert "site_id" in cols and "batch_id" in cols
        row = conn.execute("SELECT * FROM jobs WHERE id = 1").fetchone()
        assert row["name"] == "legacy run"
        assert row["site_id"] is None and row["batch_id"] is None


def test_migration_is_idempotent(tmp_path):
    db_path = tmp_path / "app.db"
    init_schema(db_path)
    init_schema(db_path)  # re-run: table_info guard must skip the ALTERs
    with connect(db_path) as conn:
        assert _job_columns(conn) >= {"site_id", "batch_id"}


def test_fresh_db_has_v2_schema(tmp_path):
    db_path = tmp_path / "app.db"
    init_schema(db_path)
    with connect(db_path) as conn:
        assert conn.execute("PRAGMA user_version").fetchone()[0] == 2
        assert {"sites", "batches", "batch_sites"} <= _table_names(conn)
        assert {"site_id", "batch_id"} <= _job_columns(conn)
