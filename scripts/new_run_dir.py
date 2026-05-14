"""Create a fresh, time-stamped output folder under ``outputs/``.

Usage::

    python scripts/new_run_dir.py                # random adjective-animal
    python scripts/new_run_dir.py my-project     # explicit project name

Prints the absolute path of the new directory on stdout.
"""
from __future__ import annotations

import argparse
import datetime as _dt
import random
import re
import sys
from pathlib import Path

ADJECTIVES = [
    "amber", "azure", "brave", "calm", "clever", "crimson", "eager",
    "feral", "gentle", "happy", "honest", "jolly", "lazy", "lively",
    "lucky", "mellow", "mighty", "nimble", "noble", "plucky", "quiet",
    "rugged", "shy", "silent", "sleepy", "spry", "stoic", "swift",
    "tame", "tidy", "valiant", "wandering", "witty", "zesty",
]

ANIMALS = [
    "badger", "beaver", "bison", "cat", "cheetah", "cougar", "dingo",
    "dog", "echidna", "falcon", "fox", "gecko", "hare", "heron",
    "ibis", "jackal", "koala", "lemur", "lynx", "magpie", "mongoose",
    "moose", "newt", "ocelot", "otter", "owl", "panda", "puffin",
    "quokka", "raccoon", "rabbit", "raven", "sparrow", "squirrel",
    "tapir", "wallaby", "wombat", "yak",
]


def random_name(rng: random.Random | None = None) -> str:
    rng = rng or random.Random()
    return f"{rng.choice(ADJECTIVES)}-{rng.choice(ANIMALS)}"


def sanitise(name: str) -> str:
    """Reduce a name to ``[a-z0-9-_]+`` lower-case."""
    s = re.sub(r"[^a-zA-Z0-9_-]+", "-", name.strip().lower())
    return s.strip("-_") or "run"


def make_run_dir(root: Path, project: str | None = None) -> Path:
    name = sanitise(project) if project else random_name()
    ts = _dt.datetime.now().strftime("%Y%m%d-%H%M%S")
    d = root / "outputs" / f"{ts}_{name}"
    d.mkdir(parents=True, exist_ok=False)
    return d


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("project", nargs="?", default=None)
    ap.add_argument(
        "--root",
        default=str(Path(__file__).resolve().parent.parent),
        help="repo root (default: parent of scripts/)",
    )
    args = ap.parse_args(argv)
    d = make_run_dir(Path(args.root), args.project)
    print(d)
    return 0


if __name__ == "__main__":
    sys.exit(main())
