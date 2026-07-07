"""ZIP export of run output bundles."""

from __future__ import annotations

import uuid
import zipfile
from pathlib import Path

from .config import Settings


def zip_directory(settings: Settings, source: Path, arc_root: str) -> Path:
    """Zip ``source`` into DATA_DIR/tmp and return the zip path.

    Written to disk (not RAM) — sizing bundles with dozens of cashflow
    workbooks reach tens of MB. Caller is responsible for unlinking after
    the response is sent.
    """
    source = Path(source)
    if not source.is_dir():
        raise FileNotFoundError(f"No output directory at {source}")
    target = settings.tmp_dir / f"{uuid.uuid4().hex}.zip"
    with zipfile.ZipFile(target, "w", zipfile.ZIP_DEFLATED) as zf:
        for path in sorted(source.rglob("*")):
            if path.is_file():
                zf.write(path, f"{arc_root}/{path.relative_to(source).as_posix()}")
    return target
