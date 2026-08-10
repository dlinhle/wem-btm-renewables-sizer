"""Write a copy of the synthesised load profile with the apartment component uplifted.

The reference complex behind `synthesized_load_profile/load_profile_30min.csv`
runs centralised GAS hot water, so its apartment electricity understates an
all-electric design (basis document section 5). This scales the apartment
component only and rebuilds `total_kwh` from the four components - it does not
scale the total, because the components have different daily shapes and
apartments peak in the evening, squarely inside the IRCR window.

    python scripts/uplift_load_profile.py --apartment-uplift-pct 33

The uplift itself comes from `synth_site_costing.uplifted_frame`, so the CSV
written here is exactly the series that script costs at the same setting.
Output schema matches the input: timestamp + the four components + total_kwh,
30-min, ISO-8601 with the +08:00 AWST offset preserved.
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(Path(__file__).resolve().parent))

from synth_site_costing import COMPONENTS, uplifted_frame  # noqa: E402

DEFAULT_LOAD = REPO / "synthesized_load_profile" / "load_profile_30min.csv"


def main(argv=None) -> int:
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    ap = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--load", type=Path, default=DEFAULT_LOAD)
    ap.add_argument("--apartment-uplift-pct", type=float, required=True)
    ap.add_argument("--out", type=Path, default=None,
                    help="default: alongside the input, suffixed _allelectric_<N>pct")
    ap.add_argument("--decimals", type=int, default=3,
                    help="rounding for the energy columns (default matches the source)")
    args = ap.parse_args(argv)

    if not args.load.exists():
        print(f"error: {args.load} not found", file=sys.stderr)
        return 2
    if args.apartment_uplift_pct <= -100:
        print("error: --apartment-uplift-pct must be greater than -100", file=sys.stderr)
        return 2

    df = uplifted_frame(args.load, args.apartment_uplift_pct)
    df = df[COMPONENTS + ["total_kwh"]].round(args.decimals)

    out = args.out or args.load.with_name(
        f"{args.load.stem}_allelectric_{args.apartment_uplift_pct:g}pct{args.load.suffix}")
    if out.resolve() == args.load.resolve():
        print("error: refusing to overwrite the source profile", file=sys.stderr)
        return 2
    out.parent.mkdir(parents=True, exist_ok=True)
    # Match the source byte format exactly: pandas would write the tz-aware
    # index space-separated ("2025-08-01 00:00:00+08:00"), but the original is
    # ISO-8601 with the T separator. isoformat() preserves the +08:00 colon,
    # which strftime's %z does not.
    df.index = df.index.map(lambda t: t.isoformat())
    df.to_csv(out, index=True, index_label="timestamp", lineterminator="\n")

    src_total = uplifted_frame(args.load, 0.0)["total_kwh"].sum()
    print(f"wrote {out}")
    print(f"  rows              {len(df):,}")
    print(f"  apartment uplift  {args.apartment_uplift_pct:g}%")
    for c in COMPONENTS:
        print(f"    {c:<26}{df[c].sum():>12,.1f} kWh")
    print(f"  {'total':<28}{df['total_kwh'].sum():>12,.1f} kWh "
          f"({df['total_kwh'].sum() / src_total - 1:+.2%} vs source)")
    print(f"  peak              {df['total_kwh'].max() * 2:>12,.1f} kW")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
