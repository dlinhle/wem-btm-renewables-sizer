"""Web app settings, sourced from environment variables.

DATA_DIR is the single writable root: SQLite DB, uploads, run outputs and
transient export zips all live under it so a Docker volume mount at that
path captures all state.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def _default_worker_budget() -> int:
    return int(os.environ.get("WORKER_BUDGET", str(os.cpu_count() or 4)))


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
    # --- bounded parallelism -------------------------------------------
    # worker_budget: global ceiling on live sweep worker processes across
    # every running job (enforced by jobs.WorkerBudget reservations).
    # max_concurrent_jobs: job-worker threads (jobs running at once).
    # batch_site_workers: sites processed concurrently inside one batch job.
    worker_budget: int = field(default_factory=_default_worker_budget)
    max_concurrent_jobs: int = field(
        default_factory=lambda: int(os.environ.get("MAX_CONCURRENT_JOBS", "2"))
    )
    batch_site_workers: int = field(
        default_factory=lambda: int(os.environ.get("BATCH_SITE_WORKERS", "0"))
    )

    def effective_batch_site_workers(self) -> int:
        """BATCH_SITE_WORKERS, or budget // sweep_workers when unset (0)."""
        if self.batch_site_workers > 0:
            return self.batch_site_workers
        return max(1, self.worker_budget // max(1, self.sweep_workers))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "app.db"

    @property
    def uploads_dir(self) -> Path:
        return self.data_dir / "uploads"

    @property
    def sites_dir(self) -> Path:
        return self.data_dir / "sites"

    @property
    def batch_inputs_dir(self) -> Path:
        return self.data_dir / "batch_inputs"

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
            self.sites_dir,
            self.batch_inputs_dir,
            self.runs_dir,
            self.batches_dir,
            self.tariff_dir,
            self.assumptions_dir,
            self.tmp_dir,
        ):
            d.mkdir(parents=True, exist_ok=True)
