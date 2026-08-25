"""Client identity for the generated business-case documents.

The business-case generators render client-facing documents that name a real
site, its NMI and the developer. This repo is public, so those names are not
committed. Supply them at run time:

    cp scripts/site_profile.example.json scripts/site_profile.json
    $EDITOR scripts/site_profile.json           # gitignored

or point $SITE_PROFILE at a file kept outside the repo entirely.

With no profile present the generators still run end to end against
placeholders, so the figures, layout and print styling can be checked without
disclosing the client. Only the names on the face of the document come from
here — every number is read from the run.
"""
from __future__ import annotations

import dataclasses
import json
import os
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_PROFILE = Path(__file__).resolve().parent / "site_profile.json"


@dataclass(frozen=True)
class SiteProfile:
    """The names that appear on the face of a generated document."""

    developer: str = "Example Developer"
    site_title: str = "an industrial site"           # <title> and <h1>
    site_meta: str = "Industrial site, WA"           # header meta row
    site_file: str = "Example Site"                  # output filename fragment
    nmi: str = "withheld"
    run_id: str = "withheld"

    @property
    def is_placeholder(self) -> bool:
        return self == SiteProfile()


def load(path: Path | None = None, *, warn: bool = True) -> SiteProfile:
    """Return the site profile, falling back to placeholders if none is set."""
    path = Path(path or os.environ.get("SITE_PROFILE") or DEFAULT_PROFILE)
    if not path.is_file():
        if warn:
            print(
                f"[site_profile] {path.name} not found — rendering with placeholder "
                f"site details. See scripts/site_profile.example.json.",
                file=sys.stderr,
            )
        return SiteProfile()

    raw = json.loads(path.read_text(encoding="utf-8"))
    known = {f.name for f in dataclasses.fields(SiteProfile)}
    unknown = set(raw) - known
    if unknown:
        raise ValueError(
            f"{path}: unknown key(s) {sorted(unknown)}; expected {sorted(known)}"
        )
    return SiteProfile(**raw)


SITE = load()
