"""Download and extract Western Power unbundled pricing tables.

SPEC §10A. This is a self-contained extractor (does not require the upstream
``wp_tariff_calculator`` package). It writes the parsed tables to JSON+CSV
under ``data/price_lists/<YYYY-YY>/`` and records a SHA-256 checksum of the
source xlsx.

Run with (defaults to the active FY; pass ``--fy`` for a specific year)::

    python -m wem_solar_bess_optimiser.data.price_refresh --fy 2026-27
"""
from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import openpyxl


WP_INDEX = "https://www.westernpower.com.au/about/what-we-do/regulation/network-access-prices/"
XLSX_URL_2025_26 = (
    "https://www.westernpower.com.au/49b2d4/siteassets/documents/network-access-prices/"
    "unbundled-pricing-tables-2025-26.xlsx"
)
XLSX_URL_2026_27 = (
    "https://www.westernpower.com.au/49b2fb/siteassets/documents/network-access-prices/"
    "fy27-price-list.xlsx"
)

# Per-FY source URL registry, so refresh()/main() can resolve a URL from an FY
# label. WP's source filename convention changed for FY27 (``fy27-price-list``);
# we always save it locally under the conventional ``unbundled-pricing-tables-<FY>.xlsx``.
XLSX_URL_BY_FY: dict[str, str] = {
    "2025-26": XLSX_URL_2025_26,
    "2026-27": XLSX_URL_2026_27,
}

DATA_ROOT = Path(__file__).parent / "price_lists"


@dataclass
class Table:
    """One Table 8.x parsed out of the xlsx."""

    table_id: str  # e.g. "Table 8.1"
    title: str
    tariffs: list[str]  # RT codes mentioned in the title
    headers: list[str]  # human-readable column names
    units: list[str]
    rows: list[list[Any]]


def download(url: str, dest: Path) -> bytes:
    dest.parent.mkdir(parents=True, exist_ok=True)
    r = httpx.get(url, timeout=60, follow_redirects=True)
    r.raise_for_status()
    dest.write_bytes(r.content)
    return r.content


def sha256_bytes(b: bytes) -> str:
    return hashlib.sha256(b).hexdigest()


_RT_RE = re.compile(r"RT\d+")
_TABLE_RE = re.compile(r"^Table\s+(\d+\.\d+\w*)\s*:\s*(.*)$", re.IGNORECASE | re.DOTALL)


def _cell(ws, r: int, c: int) -> Any:
    return ws.cell(row=r, column=c).value


def _row_b_k(ws, r: int) -> list[Any]:
    return [_cell(ws, r, c) for c in range(2, 12)]  # cols B..K


def _is_blank(vals: list[Any]) -> bool:
    return all(v is None or (isinstance(v, str) and not v.strip()) for v in vals)


def parse_xlsx(xlsx_path: Path) -> dict[str, Table]:
    """Parse the Final Price Tables sheet into a dict of Table objects.

    Algorithm (following the spec's port of the upstream extractor notebook):
    - Iterate rows in cols B:K.
    - When a cell starts with "Table 8.x", begin a new Table; capture RT codes
      from the title.
    - The next 1-3 rows are headers/units; collect them.
    - Subsequent non-blank rows are data rows; blank row closes the table.
    """
    wb = openpyxl.load_workbook(xlsx_path, data_only=True)
    ws = wb["Final Price Tables"]
    tables: dict[str, Table] = {}
    r = 1
    max_row = ws.max_row
    current: Table | None = None
    state = "scan"  # scan | headers | rows
    header_rows_collected = 0
    while r <= max_row:
        vals = _row_b_k(ws, r)
        first = vals[0]
        if isinstance(first, str):
            normalised = first.strip().replace("\n", " ")
            m = _TABLE_RE.match(normalised)
            if m:
                # close any open table
                if current is not None:
                    tables[current.table_id] = current
                title = normalised
                tariffs = _RT_RE.findall(title)
                current = Table(
                    table_id=f"Table {m.group(1)}",
                    title=title,
                    tariffs=tariffs,
                    headers=[],
                    units=[],
                    rows=[],
                )
                state = "headers"
                header_rows_collected = 0
                r += 1
                continue
        if _is_blank(vals):
            if current is not None and state == "rows":
                # blank row closes a table only once we've started collecting data
                tables[current.table_id] = current
                current = None
                state = "scan"
            r += 1
            continue
        if current is not None and state == "headers":
            cells = [v for v in vals if v is not None]
            numeric = sum(1 for v in cells if isinstance(v, (int, float)))
            if numeric == 0 and cells and header_rows_collected < 6:
                # buffer all string-only rows; we'll classify after.
                if not hasattr(current, "_buf"):
                    current._buf = []  # type: ignore[attr-defined]
                current._buf.append([str(v) if v is not None else "" for v in vals])  # type: ignore[attr-defined]
                header_rows_collected += 1
                r += 1
                continue
            # transition: this is a data row — finalise headers from the buffer.
            buf = getattr(current, "_buf", [])
            if buf:
                # Pick the row with the most non-empty cells as headers; any row
                # containing 'c/' or 'kVA' tokens is treated as units.
                def is_unit_row(row: list[str]) -> bool:
                    blob = " ".join(row).lower()
                    return ("c/" in blob) or ("kva" in blob) or ("kwh" in blob and "energy" not in blob)

                unit_rows = [row for row in buf if is_unit_row(row)]
                header_rows = [row for row in buf if not is_unit_row(row)]
                if header_rows:
                    current.headers = max(header_rows, key=lambda r: sum(1 for c in r if c))
                else:
                    current.headers = buf[0]
                if unit_rows:
                    current.units = unit_rows[-1]
            state = "rows"
        if current is not None and state == "rows":
            current.rows.append(vals)
        r += 1
    if current is not None:
        tables[current.table_id] = current
    return tables


def write_tables(tables: dict[str, Table], out_dir: Path) -> None:
    out_dir.mkdir(parents=True, exist_ok=True)
    # Write a master JSON
    out: dict[str, Any] = {}
    for tid, t in tables.items():
        out[tid] = {
            "title": t.title,
            "tariffs": t.tariffs,
            "headers": t.headers,
            "units": t.units,
            "rows": t.rows,
        }
    (out_dir / "tables.json").write_text(
        json.dumps(out, indent=2, default=str), encoding="utf-8"
    )
    # tariff_to_table mapping (RT5 -> Table 8.9, etc.)
    t2t: dict[str, str] = {}
    for tid, t in tables.items():
        for rt in t.tariffs:
            t2t.setdefault(rt, tid)
    (out_dir / "tariff_to_table_mapping.json").write_text(
        json.dumps(t2t, indent=2), encoding="utf-8"
    )


def refresh(fy: str = "2025-26", url: str | None = None) -> Path:
    """Download xlsx, validate or record checksum, extract tables, write outputs.

    ``url`` defaults to the source registered for ``fy`` in ``XLSX_URL_BY_FY``.
    The downloaded bytes are always saved under the conventional local name
    ``unbundled-pricing-tables-<fy>.xlsx`` regardless of WP's source filename.

    Returns the directory the price list was written to.
    """
    if url is None:
        url = XLSX_URL_BY_FY.get(fy)
        if url is None:
            raise ValueError(
                f"No source URL registered for FY {fy!r}; pass url=... explicitly "
                f"or add it to XLSX_URL_BY_FY."
            )
    out_dir = DATA_ROOT / fy
    xlsx_path = out_dir / f"unbundled-pricing-tables-{fy}.xlsx"
    checksums_path = out_dir / "checksums.json"
    out_dir.mkdir(parents=True, exist_ok=True)
    if xlsx_path.exists():
        content = xlsx_path.read_bytes()
    else:
        content = download(url, xlsx_path)
    digest = sha256_bytes(content)
    if checksums_path.exists():
        sums = json.loads(checksums_path.read_text(encoding="utf-8"))
        pinned = sums.get(xlsx_path.name)
        if pinned and pinned != digest:
            raise RuntimeError(
                f"Checksum mismatch for {xlsx_path.name}: pinned={pinned}, got={digest}. "
                f"WP may have re-published this xlsx; review changes before bumping the pin."
            )
        sums[xlsx_path.name] = digest
    else:
        sums = {xlsx_path.name: digest}
    checksums_path.write_text(json.dumps(sums, indent=2), encoding="utf-8")
    tables = parse_xlsx(xlsx_path)
    write_tables(tables, out_dir)
    return out_dir


def main(argv: list[str] | None = None) -> int:  # pragma: no cover
    import argparse

    p = argparse.ArgumentParser(
        description="Download + extract a Western Power unbundled price list.",
    )
    p.add_argument(
        "--fy",
        default="2025-26",
        help="FY label, e.g. 2026-27 (selects the vendored dir + local filename).",
    )
    p.add_argument(
        "--url",
        default=None,
        help="Override source xlsx URL. Defaults to XLSX_URL_BY_FY[fy].",
    )
    args = p.parse_args(argv)
    out_dir = refresh(fy=args.fy, url=args.url)
    print(f"Wrote price list to: {out_dir}")
    print(f"Tables: {sorted((out_dir).glob('*.json'))}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main())
