"""Web app settings, sourced from environment variables.

DATA_DIR is the single writable root: SQLite DB, uploads, run outputs and
transient export zips all live under it so a Docker volume mount at that
path captures all state.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class Settings:
    data_dir: Path = field(
        default_factory=lambda: Path(os.environ.get("DATA_DIR", "web_data"))
    )
    secret_key: str = field(
        default_factory=lambda: os.environ.get("SECRET_KEY", "dev-insecure")
    )
    sweep_workers: int = field(
        default_factory=lambda: int(os.environ.get("SWEEP_WORKERS", "1"))
    )
    cookie_secure: bool = field(
        default_factory=lambda: os.environ.get("COOKIE_SECURE", "0") == "1"
    )
    session_ttl_days: int = 14

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def runs_dir(self) -> Path:
        return self.data_dir / "runs"

    @property
    def batches_dir(self) -> Path:
        return self.data_dir / "batches"

    @property
    def tariff_dir(self) -> Path:
        return self.data_dir / "tariff"

    @property
    def assumptions_dir(self) -> Path:
        return self.data_dir / "assumptions"

    @property
    def tmp_dir(self) -> Path:
        return self.data_dir / "tmp"

    def ensure_dirs(self) -> None:
        for d in (
            self.data_dir,
            self.uploads_dir,
            self.runs_dir,
            self.batches_dir,
            self.tariff_dir,
            self.assumptions_dir,
            self.tmp_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
