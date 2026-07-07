"""Upload handling: save, NEM12 sniff/NMI listing, batch zip extraction."""

from __future__ import annotations

import re
import uuid
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

import pandas as pd

from .. import api
from ..batch import _discover_projects, _sanitise_project_name
from ..io.nem12 import parse_nem12
from .config import Settings

_SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._-]+")

ALLOWED_SUFFIXES = {".csv", ".dat", ".nem12", ".zip"}


class UploadError(ValueError):
    pass


def sanitise_filename(name: str) -> str:
    base = Path(name).name
    safe = _SAFE_NAME_RE.sub("_", base).strip("._")
    return safe or "upload"


def save_upload(settings: Settings, filename: str, content: bytes) -> tuple[str, Path]:
    """Persist an uploaded file under a fresh uploads/<uuid>/ dir."""
    suffix = Path(filename).suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise UploadError(
            f"Unsupported file type {suffix!r} — expected CSV, NEM12 (.dat/.nem12) or ZIP"
        )
    upload_id = uuid.uuid4().hex
    target_dir = settings.uploads_dir / upload_id
    target_dir.mkdir(parents=True)
    target = target_dir / sanitise_filename(filename)
    target.write_bytes(content)
    return upload_id, target


def resolve_upload(settings: Settings, upload_id: str) -> Path:
    """Return the uploads dir for an id, rejecting anything path-like."""
    if not re.fullmatch(r"[0-9a-f]{32}", upload_id or ""):
        raise UploadError("Invalid upload id")
    d = settings.uploads_dir / upload_id
    if not d.is_dir():
        raise UploadError("Upload not found")
    return d


def single_load_file(upload_dir: Path) -> Path:
    files = sorted(p for p in upload_dir.iterdir() if p.is_file())
    if not files:
        raise UploadError("Upload contains no file")
    return files[0]


def is_nem12(path: Path) -> bool:
    if path.suffix.lower() in {".dat", ".nem12"}:
        return True
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            first = fh.readline().strip()
        return first.startswith("100,NEM12") or first.startswith("100,NEM13")
    except OSError:
        return False


def list_nmis(path: Path) -> list[str]:
    return sorted({k[0] for k in parse_nem12(path).keys()})


@dataclass
class LoadPreview:
    upload_id: str
    filename: str
    source_type: str            # "NEM12" | "CSV"
    nmis: list[str]             # empty for CSV
    nmi: Optional[str]          # the NMI actually previewed
    annual_mwh: float
    start: str
    end: str
    error: Optional[str] = None


def preview_load(settings: Settings, upload_id: str, nmi: Optional[str] = None) -> LoadPreview:
    """Parse the uploaded file the same way a job will, surfacing errors early."""
    upload_dir = resolve_upload(settings, upload_id)
    path = single_load_file(upload_dir)
    nem12 = is_nem12(path)
    nmis = list_nmis(path) if nem12 else []
    try:
        series = api.load_profile(path, nmi=nmi)
    except Exception as exc:  # parse/coverage errors are user-facing here
        return LoadPreview(
            upload_id=upload_id, filename=path.name,
            source_type="NEM12" if nem12 else "CSV",
            nmis=nmis, nmi=nmi, annual_mwh=0.0, start="", end="",
            error=str(exc),
        )
    return LoadPreview(
        upload_id=upload_id,
        filename=path.name,
        source_type="NEM12" if nem12 else "CSV",
        nmis=nmis,
        nmi=series.attrs.get("nmi", nmi),
        annual_mwh=round(float(series.sum()) / 1000.0, 1),
        start=str(pd.Timestamp(series.index[0]).date()),
        end=str(pd.Timestamp(series.index[-1]).date()),
    )


# ---------------------------------------------------------------------------
# Batch uploads
# ---------------------------------------------------------------------------


def save_batch_upload(
    settings: Settings, files: list[tuple[str, bytes]]
) -> tuple[str, Path]:
    """Save a batch upload: one zip of project folders, or loose load files.

    Returns (upload_id, batch_inputs_dir) where batch_inputs_dir has one
    subdirectory per project — the layout ``run_batch`` expects.
    """
    if not files:
        raise UploadError("No files supplied")
    upload_id = uuid.uuid4().hex
    root = settings.uploads_dir / upload_id
    root.mkdir(parents=True)

    if len(files) == 1 and files[0][0].lower().endswith(".zip"):
        _extract_zip(files[0][1], root)
    else:
        for filename, content in files:
            suffix = Path(filename).suffix.lower()
            if suffix not in {".csv", ".dat", ".nem12"}:
                raise UploadError(f"Unsupported file type in batch: {filename!r}")
            safe = sanitise_filename(filename)
            project = _sanitise_project_name(Path(safe).stem)
            project_dir = root / project
            project_dir.mkdir(exist_ok=True)
            (project_dir / safe).write_bytes(content)

    if not _discover_projects(root):
        raise UploadError(
            "No projects found — a batch zip must contain one folder per project, "
            "each with a load file (CSV or NEM12)"
        )
    return upload_id, root


def _extract_zip(content: bytes, root: Path) -> None:
    import io as _io

    with zipfile.ZipFile(_io.BytesIO(content)) as zf:
        for info in zf.infolist():
            if info.is_dir():
                continue
            name = info.filename
            # zip-slip guard: resolve inside root, reject absolute / traversal names
            target = (root / name).resolve()
            if not target.is_relative_to(root.resolve()):
                raise UploadError(f"Zip entry escapes archive root: {name!r}")
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(zf.read(info))


def batch_projects(settings: Settings, upload_id: str) -> list[tuple[str, Path]]:
    return _discover_projects(resolve_upload(settings, upload_id))
