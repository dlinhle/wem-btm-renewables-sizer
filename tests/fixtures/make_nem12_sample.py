"""Generate a small valid NEM12 v2 fixture file (2 days, 48 intervals each)."""
from __future__ import annotations

import argparse
from datetime import date, datetime, timedelta
from pathlib import Path


def make_nem12(out: Path, n_days: int = 7) -> float:
    nmi = "12345678901"
    start = date(2024, 1, 1)
    lines = []
    lines.append("100,NEM12,202401010000,SENDER,RECIPIENT")
    lines.append(f"200,{nmi},E1Q1,1,E1,N1,METER1,kWh,30,")
    total = 0.0
    for d in range(n_days):
        day = start + timedelta(days=d)
        # 48 intervals; flat 0.5 kWh per interval (= 24 kWh/day)
        readings = [f"{0.5:.3f}" for _ in range(48)]
        for r in readings:
            total += float(r)
        ds = day.strftime("%Y%m%d")
        lines.append(f"300,{ds},{','.join(readings)},A,,,,")
    lines.append("900")
    out.write_text("\n".join(lines), encoding="utf-8")
    return total


if __name__ == "__main__":  # pragma: no cover
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", default="nem12_sample.dat")
    ap.add_argument("--days", type=int, default=7)
    args = ap.parse_args()
    total = make_nem12(Path(args.out), n_days=args.days)
    print(f"wrote {args.out} ({args.days} days, total kWh = {total:.3f})")
