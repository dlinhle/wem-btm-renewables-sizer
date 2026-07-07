"""Global assumption versions: YAML text stored in DB, validated by the core loader."""

from __future__ import annotations

import sqlite3
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from ..api import DEFAULT_COST_STACK_YAML
from ..cost_stack.yaml_loader import load_cost_stack
from .config import Settings
from .db import connect, query_all, query_one


@dataclass
class ValidationResult:
    ok: bool
    error: Optional[str] = None
    summary: Optional[str] = None


def validate_yaml(yaml_text: str) -> ValidationResult:
    """Round-trip the candidate text through the real loader."""
    with tempfile.NamedTemporaryFile(
        "w", suffix=".yaml", delete=False, encoding="utf-8"
    ) as fh:
        fh.write(yaml_text)
        tmp = Path(fh.name)
    try:
        stack = load_cost_stack(tmp)
    except Exception as exc:
        return ValidationResult(ok=False, error=str(exc))
    finally:
        tmp.unlink(missing_ok=True)
    dev = "on" if stack.developer and stack.developer.enabled else "off"
    summary = (
        f"energy mode: {stack.energy_pricing.mode}; "
        f"IRCR mode: {stack.ircr.mode}; developer overlay: {dev}"
    )
    return ValidationResult(ok=True, summary=summary)


def seed_default_version(settings: Settings) -> None:
    """Insert v1 from the packaged template if no versions exist yet."""
    with connect(settings.db_path) as conn:
        row = query_one(conn, "SELECT COUNT(*) AS n FROM assumption_versions")
        if row["n"]:
            return
        yaml_text = Path(DEFAULT_COST_STACK_YAML).read_text(encoding="utf-8")
        conn.execute(
            "INSERT INTO assumption_versions (comment, yaml_text, is_active) "
            "VALUES ('Packaged default template', ?, 1)",
            (yaml_text,),
        )
    materialize_all(settings)


def create_version(
    settings: Settings, yaml_text: str, comment: str, user_id: int, activate: bool
) -> int:
    with connect(settings.db_path) as conn:
        if activate:
            conn.execute("UPDATE assumption_versions SET is_active = 0")
        cur = conn.execute(
            "INSERT INTO assumption_versions (created_by, comment, yaml_text, is_active) "
            "VALUES (?, ?, ?, ?)",
            (user_id, comment, yaml_text, 1 if activate else 0),
        )
        version_id = cur.lastrowid
    _materialize(settings, version_id, yaml_text)
    return version_id


def activate_version(settings: Settings, version_id: int) -> None:
    with connect(settings.db_path) as conn:
        conn.execute("UPDATE assumption_versions SET is_active = 0")
        conn.execute(
            "UPDATE assumption_versions SET is_active = 1 WHERE id = ?", (version_id,)
        )


def get_version(conn: sqlite3.Connection, version_id: int) -> sqlite3.Row | None:
    return query_one(conn, "SELECT * FROM assumption_versions WHERE id = ?", (version_id,))


def active_version(conn: sqlite3.Connection) -> sqlite3.Row | None:
    return query_one(conn, "SELECT * FROM assumption_versions WHERE is_active = 1")


def list_versions(conn: sqlite3.Connection) -> list[sqlite3.Row]:
    return query_all(
        conn,
        "SELECT av.*, u.username AS author FROM assumption_versions av "
        "LEFT JOIN users u ON u.id = av.created_by ORDER BY av.id DESC",
    )


def _materialize(settings: Settings, version_id: int, yaml_text: str) -> Path:
    path = settings.assumptions_dir / f"v{version_id}.yaml"
    path.write_text(yaml_text, encoding="utf-8")
    return path


def materialize_all(settings: Settings) -> None:
    """Ensure every version row has its on-disk YAML (idempotent, run at startup)."""
    with connect(settings.db_path) as conn:
        rows = query_all(conn, "SELECT id, yaml_text FROM assumption_versions")
    for row in rows:
        path = settings.assumptions_dir / f"v{row['id']}.yaml"
        if not path.exists():
            _materialize(settings, row["id"], row["yaml_text"])


def version_yaml_path(settings: Settings, version_id: int) -> Path:
    path = settings.assumptions_dir / f"v{version_id}.yaml"
    if not path.exists():
        with connect(settings.db_path) as conn:
            row = get_version(conn, version_id)
        if row is None:
            raise FileNotFoundError(f"No assumption version {version_id}")
        _materialize(settings, version_id, row["yaml_text"])
    return path
