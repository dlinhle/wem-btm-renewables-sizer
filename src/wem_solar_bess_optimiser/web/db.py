"""SQLite helpers: connections, schema, and tiny query conveniences.

Connections are short-lived and per-use (request handlers and the job worker
each open their own). WAL mode allows the worker thread to write while
requests read; busy_timeout papers over the rare write-write overlap.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

SCHEMA_VERSION = 2

_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    id INTEGER PRIMARY KEY,
    username TEXT UNIQUE NOT NULL,
    password_hash TEXT NOT NULL,
    role TEXT NOT NULL CHECK(role IN ('admin','user')),
    disabled INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS sessions (
    token TEXT PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    expires_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS assumption_versions (
    id INTEGER PRIMARY KEY,
    created_by INTEGER REFERENCES users(id),
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    comment TEXT,
    yaml_text TEXT NOT NULL,
    is_active INTEGER NOT NULL DEFAULT 0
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
    assumptions_version_id INTEGER REFERENCES assumption_versions(id),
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

CREATE INDEX IF NOT EXISTS idx_jobs_user ON jobs(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);
CREATE INDEX IF NOT EXISTS idx_sessions_user ON sessions(user_id);

CREATE TABLE IF NOT EXISTS sites (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    nmi TEXT,
    source_type TEXT NOT NULL CHECK(source_type IN ('NEM12','CSV')),
    load_filename TEXT NOT NULL,
    annual_mwh REAL,
    period_start TEXT,
    period_end TEXT,
    voltage TEXT NOT NULL DEFAULT 'LV' CHECK(voltage IN ('LV','HV')),
    power_factor REAL NOT NULL DEFAULT 0.9,
    tni TEXT NOT NULL DEFAULT 'WMUR',
    distance_to_substation_km REAL NOT NULL DEFAULT 0.0,
    cmd_kva REAL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS batches (
    id INTEGER PRIMARY KEY,
    user_id INTEGER NOT NULL REFERENCES users(id),
    name TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS batch_sites (
    batch_id INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    site_id  INTEGER NOT NULL REFERENCES sites(id)   ON DELETE CASCADE,
    position INTEGER NOT NULL DEFAULT 0,
    PRIMARY KEY (batch_id, site_id)
);

CREATE INDEX IF NOT EXISTS idx_sites_user ON sites(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_batches_user ON batches(user_id, id DESC);
CREATE INDEX IF NOT EXISTS idx_batch_sites_site ON batch_sites(site_id);
"""


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=5.0)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def init_schema(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    with connect(db_path) as conn:
        conn.executescript(_SCHEMA)
        version = conn.execute("PRAGMA user_version").fetchone()[0]
        _migrate(conn, version)
        if version < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")


def _migrate(conn: sqlite3.Connection, from_version: int) -> None:
    """Additive migrations for pre-existing databases.

    New tables are handled by the idempotent CREATE IF NOT EXISTS in
    ``_SCHEMA``; only column adds need explicit steps (SQLite has no
    ``ADD COLUMN IF NOT EXISTS``). Guarded by ``table_info`` so re-running
    is safe even if ``user_version`` is out of step with reality.
    """
    if from_version < 2:
        cols = {r["name"] for r in conn.execute("PRAGMA table_info(jobs)")}
        if "site_id" not in cols:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN site_id INTEGER "
                "REFERENCES sites(id) ON DELETE SET NULL"
            )
        if "batch_id" not in cols:
            conn.execute(
                "ALTER TABLE jobs ADD COLUMN batch_id INTEGER "
                "REFERENCES batches(id) ON DELETE SET NULL"
            )
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_site ON jobs(site_id)")
        conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_batch ON jobs(batch_id)")


def query_one(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> sqlite3.Row | None:
    return conn.execute(sql, params).fetchone()


def query_all(conn: sqlite3.Connection, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
    return conn.execute(sql, params).fetchall()
