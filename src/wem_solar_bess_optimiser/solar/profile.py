"""Solar profile sources. SPEC §4.1."""
from __future__ import annotations

import math
from pathlib import Path
from typing import Literal

import numpy as np
import pandas as pd


def load_user_csv(path: str | Path, target_index: pd.DatetimeIndex | None = None) -> pd.Series:
    """Load a normalised solar profile CSV with columns Interval_Start, kWh_per_kW."""
    df = pd.read_csv(path)
    if "Interval_Start" not in df.columns or "kWh_per_kW" not in df.columns:
        raise ValueError("Solar CSV requires Interval_Start and kWh_per_kW columns")
    df["Interval_Start"] = pd.to_datetime(df["Interval_Start"])
    s = df.set_index("Interval_Start")["kWh_per_kW"].sort_index()
    annual = s.sum()
    if not (1000.0 < annual < 2200.0):
        import logging
        logging.getLogger(__name__).warning(
            "Solar CSV annual sum %.0f kWh/kW outside typical 1000-2200 range", annual
        )
    if target_index is not None:
        s = s.reindex(target_index, method="nearest", tolerance=pd.Timedelta(minutes=30)).fillna(0.0)
    return s


def synthetic_profile(
    index: pd.DatetimeIndex,
    peak_hour: int = 12,
    annual_kwh_per_kw: float = 1650.0,
) -> pd.Series:
    """Generate a deterministic synthetic profile for tests and fallback.

    Half-sine across daylight hours (07:00-19:00), zero at night, scaled to the
    requested annual yield.
    """
    hours = np.asarray(index.hour, dtype=float) + np.asarray(index.minute, dtype=float) / 60.0
    daylight = (hours >= 7) & (hours <= 19)
    intensity = np.zeros(len(index))
    h = hours[daylight]
    # sin^2 gives a sharper midday peak (peak-to-avg ≈ 2.0), closer to real PV
    intensity[daylight] = np.clip(np.sin(np.pi * (h - 7) / 12.0), 0.0, None) ** 2
    # Seasonal scaling: weaker in winter (Jun = month 6), stronger in summer (Dec).
    month = np.asarray(index.month, dtype=float)
    seasonal = 1.0 + 0.25 * np.cos(2 * math.pi * (month - 12) / 12.0)
    raw = intensity * seasonal
    # Sum is per-30min; scale to annual_kwh_per_kw.
    total = raw.sum()
    scale = annual_kwh_per_kw / total if total > 0 else 0.0
    return pd.Series(raw * scale, index=index, name="kWh_per_kW")


def pvgis_profile(
    lat: float,
    lon: float,
    tilt: float | None = None,
    azimuth: float = 0.0,
    target_index: pd.DatetimeIndex | None = None,
    cache_dir: Path | None = None,
) -> pd.Series:
    """Fetch a typical-year hourly normalised profile from PVGIS.

    SPEC §4.1 (#2). Falls back to synthetic if the API is unreachable.
    """
    import httpx

    if tilt is None:
        tilt = abs(lat)
    if cache_dir is None:
        cache_dir = Path.home() / ".cache" / "wem-optimiser"
    cache_dir.mkdir(parents=True, exist_ok=True)
    cache = cache_dir / f"pvgis-{lat:.4f}-{lon:.4f}-{tilt:.0f}-{azimuth:.0f}.parquet"
    if cache.exists():
        df = pd.read_parquet(cache)
    else:
        try:
            params = {
                "lat": lat,
                "lon": lon,
                "peakpower": 1,
                "loss": 0,
                "outputformat": "json",
                "pvcalculation": 1,
                "mountingplace": "free",
                "optimalangles": 0,
                "angle": tilt,
                "aspect": azimuth,
            }
            r = httpx.get("https://re.jrc.ec.europa.eu/api/v5_3/seriescalc", params=params, timeout=30)
            r.raise_for_status()
            payload = r.json()
            hourly = pd.DataFrame(payload["outputs"]["hourly"])
            hourly["time"] = pd.to_datetime(hourly["time"], format="%Y%m%d:%H%M")
            df = hourly.set_index("time")[["P"]] / 1000.0  # Wh → kWh per kWp
            df.to_parquet(cache)
        except Exception as exc:  # pragma: no cover
            import logging
            logging.getLogger(__name__).warning("PVGIS fetch failed: %s; using synthetic", exc)
            if target_index is None:
                target_index = pd.date_range("2024-01-01", periods=48 * 365, freq="30min")
            return synthetic_profile(target_index)
    # Convert hourly → 30-min by splitting energy in halves.
    half = df["P"] / 2.0
    p1 = pd.Series(half.values, index=df.index, name="kWh_per_kW")
    p2 = pd.Series(half.values, index=df.index + pd.Timedelta(minutes=30), name="kWh_per_kW")
    s = pd.concat([p1, p2]).sort_index()
    if target_index is not None:
        s = s.reindex(target_index, method="nearest", tolerance=pd.Timedelta(minutes=30)).fillna(0.0)
    return s


_HELIOSCOPE_BASE_KWP = 100.0   # all helioscope CSVs are sized to 100 kWp DC
_REPO_ROOT = Path(__file__).resolve().parent.parent.parent.parent
_HELIOSCOPE_DEFAULT_ROOT = _REPO_ROOT / "solar_base_data"
_USER_PROFILES_DEFAULT_ROOT = _REPO_ROOT / "inputs" / "solar_profiles"


def list_user_solar_profiles(root: Path | None = None) -> list[Path]:
    """Return user-supplied Helioscope CSVs under ``inputs/solar_profiles/``."""
    root = Path(root) if root is not None else _USER_PROFILES_DEFAULT_ROOT
    if not root.exists():
        return []
    return sorted(p for p in root.glob("*.csv"))


def _load_helioscope_csv(
    path: Path,
    base_kwp: float = _HELIOSCOPE_BASE_KWP,
) -> pd.Series:
    """Parse a Helioscope hourly CSV (``timestamp``, ``grid_power`` Wh) into a
    30-min kWh/kW DC profile. Shared by azimuth-keyed and user-supplied modes.
    """
    df = pd.read_csv(path, usecols=["timestamp", "grid_power"])
    df["timestamp"] = pd.to_datetime(df["timestamp"], errors="coerce")
    df = df.dropna(subset=["timestamp"]).set_index("timestamp")
    df["grid_power"] = df["grid_power"].fillna(0.0).astype(float)
    kwh_per_kw = df["grid_power"] / 1000.0 / base_kwp
    half = kwh_per_kw / 2.0
    first = pd.Series(half.values, index=kwh_per_kw.index, name="kWh_per_kW")
    second = pd.Series(
        half.values, index=kwh_per_kw.index + pd.Timedelta(minutes=30),
        name="kWh_per_kW",
    )
    profile = pd.concat([first, second]).sort_index()
    profile.attrs.update({
        "source_file": str(path),
        "base_kwp": float(base_kwp),
    })
    return profile


def user_solar_profile(
    path: Path | str,
    target_index: pd.DatetimeIndex | None = None,
    base_kwp: float = _HELIOSCOPE_BASE_KWP,
) -> pd.Series:
    """Load a user-supplied Helioscope CSV (e.g. one from
    ``inputs/solar_profiles/``) and return a 30-min kWh/kW DC profile.
    """
    p = Path(path)
    if not p.exists():
        raise FileNotFoundError(f"Solar profile not found: {p}")
    profile = _load_helioscope_csv(p, base_kwp=base_kwp)
    if target_index is not None:
        attrs = dict(profile.attrs)
        profile = normalise_to_target(profile, target_index)
        profile.attrs.update(attrs)
    return profile


def list_helioscope_azimuths(root: Path | None = None) -> list[int]:
    """Return the azimuth folders available under ``solar_base_data/``."""
    root = Path(root) if root is not None else _HELIOSCOPE_DEFAULT_ROOT
    if not root.exists():
        return []
    azs: list[int] = []
    for child in root.iterdir():
        if not child.is_dir():
            continue
        try:
            azs.append(int(child.name))
        except ValueError:
            continue
    return sorted(azs)


def _resolve_helioscope_azimuth(requested: int, available: list[int]) -> int:
    """Round to the nearest available azimuth folder (treating 360 ≡ 0)."""
    if not available:
        raise FileNotFoundError("No helioscope azimuth folders found.")
    req = int(requested) % 360
    candidates = [(a, min(abs(req - a), 360 - abs(req - a))) for a in available]
    candidates.sort(key=lambda t: (t[1], t[0]))
    return candidates[0][0]


def helioscope_profile(
    azimuth_deg: int,
    target_index: pd.DatetimeIndex | None = None,
    root: Path | None = None,
) -> pd.Series:
    """Load a Helioscope hourly grid_power CSV and return a 30-min kWh/kWp profile.

    The CSVs under ``solar_base_data/<azimuth>/`` carry hourly ``grid_power``
    in Wh for a 100 kWp DC / 80 kW AC system (1.25 DC-AC ratio). This loader
    normalises to **kWh per kW DC** so the result can be scaled by the
    candidate solar size — i.e. 500 kW = 5× this profile.

    Steps:
      1. Pick the folder whose azimuth is closest to ``azimuth_deg`` (360 ≡ 0).
      2. Parse the CSV, drop unused columns, fill NaN ``grid_power`` with 0.
      3. Convert Wh → kWh (÷1000) and divide by 100 kWp → kWh/kW.
      4. Split each hour into two equal 30-min halves (energy aggregation).
      5. Reindex to ``target_index`` by month-day-time when supplied.
    """
    root = Path(root) if root is not None else _HELIOSCOPE_DEFAULT_ROOT
    available = list_helioscope_azimuths(root)
    if not available:
        raise FileNotFoundError(
            f"No helioscope azimuth folders under {root}. "
            f"Run zip extraction first."
        )
    chosen_az = _resolve_helioscope_azimuth(azimuth_deg, available)
    folder = root / str(chosen_az)
    csvs = sorted(folder.glob("*.csv"))
    if not csvs:
        raise FileNotFoundError(
            f"No CSV in {folder}. Extract the helioscope zip first."
        )
    profile = _load_helioscope_csv(csvs[0])
    profile.attrs["azimuth_requested"] = int(azimuth_deg)
    profile.attrs["azimuth_used"] = int(chosen_az)
    if target_index is not None:
        attrs = dict(profile.attrs)
        profile = normalise_to_target(profile, target_index)
        profile.attrs.update(attrs)
    return profile


def normalise_to_target(
    source: pd.Series,
    target_index: pd.DatetimeIndex,
) -> pd.Series:
    """Align a normalised solar profile to a target index by month-of-year matching."""
    src_by_doy_time = pd.Series(
        source.values,
        index=pd.MultiIndex.from_arrays([source.index.month, source.index.day, source.index.hour, source.index.minute]),
    )
    keys = list(zip(target_index.month, target_index.day, target_index.hour, target_index.minute))
    values = []
    for k in keys:
        try:
            values.append(float(src_by_doy_time.loc[k] if k in src_by_doy_time.index else 0.0))
        except KeyError:
            values.append(0.0)
    return pd.Series(values, index=target_index, dtype=float, name="kWh_per_kW")
