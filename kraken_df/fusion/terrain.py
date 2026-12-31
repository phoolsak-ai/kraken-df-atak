"""Terrain Elevation Profile, Offline SRTM (.hgt) Reader, and Fresnel / Knife-Edge LOS Engine.

Supports 3-tier elevation lookup (works both online and 100% offline in the field):
  1. Local NASA SRTM1 (3601x3601) / SRTM3 (1201x1201) binary `.hgt` tiles in `data/srtm/`
     (same standard SRTM tiles used by ATAK / QGIS — e.g. N13E100.hgt, N18E098.hgt)
  2. Persistent local disk cache (`data/elevation_cache.json`)
  3. Free online DEM APIs (Open-Meteo Copernicus/SRTM90 -> Open-Topo-Data SRTM90m fallback)
  4. Safe flat-earth fallback (0m ASL) when completely offline with no local `.hgt` tiles
"""

from __future__ import annotations

import json
import logging
import math
from pathlib import Path
import struct
from typing import Any, Optional
import zipfile

import httpx

from kraken_df.fusion.geo import destination_point, haversine_m, initial_bearing_deg
from kraken_df.fusion.mgrs import wgs84_to_mgrs

logger = logging.getLogger("kraken_df.terrain")

SPEED_OF_LIGHT_M_S = 299_792_458.0
EARTH_RADIUS_M = 6_371_008.8
EFFECTIVE_EARTH_RADIUS_M = EARTH_RADIUS_M * (4.0 / 3.0)  # Standard k=4/3 radio refractivity

SRTM1_SAMPLES = 3601  # 1 arc-second (~30m), 25,934,402 bytes
SRTM3_SAMPLES = 1201  # 3 arc-second (~90m),  2,884,802 bytes
SRTM_VOID = -32768


def srtm_tile_name(lat: float, lon: float) -> str:
    """Return canonical SRTM tile filename (e.g. 'N13E100.hgt') covering (lat, lon)."""
    lat_floor = math.floor(lat)
    lon_floor = math.floor(lon)
    ns = "N" if lat_floor >= 0 else "S"
    ew = "E" if lon_floor >= 0 else "W"
    return f"{ns}{abs(lat_floor):02d}{ew}{abs(lon_floor):03d}.hgt"


def read_srtm_hgt_elevation(hgt_path: Path, lat: float, lon: float) -> Optional[float]:
    """Read bilinearly interpolated ground elevation (m ASL) from a standard SRTM .hgt file."""
    if not hgt_path.exists():
        return None
    file_size = hgt_path.stat().st_size
    if file_size == SRTM1_SAMPLES * SRTM1_SAMPLES * 2:
        n = SRTM1_SAMPLES
    elif file_size == SRTM3_SAMPLES * SRTM3_SAMPLES * 2:
        n = SRTM3_SAMPLES
    else:
        # Also allow compact test/custom square int16 grids (e.g. 121x121)
        total_pts = file_size // 2
        side = int(math.isqrt(total_pts))
        if side >= 2 and side * side * 2 == file_size:
            n = side
        else:
            return None

    lat_floor = math.floor(lat)
    lon_floor = math.floor(lon)
    frac_lat = max(0.0, min(1.0, lat - lat_floor))
    frac_lon = max(0.0, min(1.0, lon - lon_floor))

    # Row 0 is the NORTHERN edge (lat_floor + 1), row n-1 is the SOUTHERN edge (lat_floor)
    row_f = (1.0 - frac_lat) * (n - 1)
    col_f = frac_lon * (n - 1)

    r0 = min(n - 2, max(0, int(math.floor(row_f))))
    c0 = min(n - 2, max(0, int(math.floor(col_f))))
    r1 = r0 + 1
    c1 = c0 + 1
    dr = row_f - r0
    dc = col_f - c0

    with hgt_path.open("rb") as fh:
        vals: list[Optional[float]] = []
        for rr, cc in ((r0, c0), (r0, c1), (r1, c0), (r1, c1)):
            offset = (rr * n + cc) * 2
            fh.seek(offset)
            raw = fh.read(2)
            if len(raw) < 2:
                vals.append(None)
            else:
                v = struct.unpack(">h", raw)[0]
                vals.append(None if v == SRTM_VOID else float(v))

    valid = [v for v in vals if v is not None]
    if not valid:
        return None
    if len(valid) < 4:
        return round(sum(valid) / len(valid), 1)

    v00, v01, v10, v11 = vals[0], vals[1], vals[2], vals[3]
    assert v00 is not None and v01 is not None and v10 is not None and v11 is not None
    top = v00 * (1.0 - dc) + v01 * dc
    bot = v10 * (1.0 - dc) + v11 * dc
    return round(top * (1.0 - dr) + bot * dr, 1)


def knife_edge_diffraction_loss_db(nu: float) -> float:
    """ITU-R P.526 single knife-edge diffraction loss J(nu) in dB."""
    if nu <= -0.78:
        return 0.0
    val = math.sqrt((nu - 0.1) ** 2 + 1.0) + nu - 0.1
    return round(max(0.0, 6.9 + 20.0 * math.log10(max(val, 1e-6))), 2)


def sample_path_points(
    lat1: float, lon1: float, lat2: float, lon2: float, num_samples: int = 40
) -> list[tuple[float, float, float]]:
    """Sample (lat, lon, dist_m) along the great-circle path between station and target."""
    n = max(8, min(120, num_samples))
    total_m = haversine_m(lat1, lon1, lat2, lon2)
    az_deg = initial_bearing_deg(lat1, lon1, lat2, lon2) if total_m > 0.1 else 0.0
    pts: list[tuple[float, float, float]] = []
    for i in range(n):
        if i == 0:
            pts.append((round(lat1, 6), round(lon1, 6), 0.0))
        elif i == n - 1:
            pts.append((round(lat2, 6), round(lon2, 6), total_m))
        else:
            d_m = total_m * (i / (n - 1))
            lat, lon = destination_point(lat1, lon1, az_deg, d_m)
            pts.append((round(lat, 6), round(lon, 6), d_m))
    return pts


class TerrainElevationProvider:
    """3-tier elevation provider: Local SRTM .hgt -> Local Disk Cache -> Online SRTM90 API."""

    def __init__(
        self,
        srtm_dir: str = "data/srtm",
        cache_path: str = "data/elevation_cache.json",
        allow_online: bool = True,
    ) -> None:
        self.srtm_dir = Path(srtm_dir)
        self.cache_path = Path(cache_path)
        self.allow_online = allow_online
        self._cache: dict[str, float] = {}
        self._load_cache()
        self._http = httpx.AsyncClient(
            timeout=8.0,
            headers={"User-Agent": "KrakenDF-ATAK-Terrain/0.2"},
        )

    def _load_cache(self) -> None:
        if self.cache_path.exists():
            try:
                raw = json.loads(self.cache_path.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    self._cache = {str(k): float(v) for k, v in raw.items()}
            except Exception:
                self._cache = {}

    def _save_cache(self) -> None:
        try:
            self.cache_path.parent.mkdir(parents=True, exist_ok=True)
            # Cap disk cache size at 25,000 points
            if len(self._cache) > 25000:
                keys = list(self._cache.keys())[-20000:]
                self._cache = {k: self._cache[k] for k in keys}
            self.cache_path.write_text(json.dumps(self._cache), encoding="utf-8")
        except Exception:
            pass

    async def close(self) -> None:
        await self._http.aclose()

    def list_srtm_tiles(self) -> list[dict[str, Any]]:
        if not self.srtm_dir.exists():
            return []
        tiles = []
        for p in sorted(self.srtm_dir.glob("*.hgt")):
            sz = p.stat().st_size
            res = "SRTM1 (~30m)" if sz == SRTM1_SAMPLES * SRTM1_SAMPLES * 2 else (
                "SRTM3 (~90m)" if sz == SRTM3_SAMPLES * SRTM3_SAMPLES * 2 else "Custom HGT"
            )
            tiles.append({"filename": p.name, "size_mb": round(sz / (1024 * 1024), 2), "resolution": res})
        return tiles

    def import_srtm_from_path(self, filename: str, src_path: Path) -> list[str]:
        """Stream-import an uploaded .hgt file or extract .hgt members from a .zip on disk."""
        import shutil

        self.srtm_dir.mkdir(parents=True, exist_ok=True)
        imported: list[str] = []
        lower = filename.lower()
        if lower.endswith(".zip"):
            with zipfile.ZipFile(src_path, "r") as zf:
                for member in zf.namelist():
                    if member.lower().endswith(".hgt") and not member.endswith("/"):
                        base = Path(member).name.upper()
                        if base.endswith(".HGT"):
                            base = base[:-4] + ".hgt"
                        dest = self.srtm_dir / base
                        with zf.open(member, "r") as src_fh, dest.open("wb") as dst_fh:
                            shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
                        imported.append(base)
        elif lower.endswith(".hgt"):
            base = Path(filename).name.upper()
            base = base[:-4] + ".hgt"
            dest = self.srtm_dir / base
            with src_path.open("rb") as src_fh, dest.open("wb") as dst_fh:
                shutil.copyfileobj(src_fh, dst_fh, length=1024 * 1024)
            imported.append(base)
        else:
            raise ValueError("Unsupported file type — upload .hgt or .hgt.zip SRTM files")
        if not imported:
            raise ValueError("No .hgt files found inside archive")
        return imported

    def import_srtm_upload(self, filename: str, raw_bytes: bytes) -> list[str]:
        """Save an uploaded .hgt file or extract .hgt files from a .zip into data/srtm/."""
        import tempfile

        suffix = ".zip" if filename.lower().endswith(".zip") else ".hgt"
        with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
            tf.write(raw_bytes)
            tmp_path = Path(tf.name)
        try:
            return self.import_srtm_from_path(filename, tmp_path)
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    def status_dict(self) -> dict[str, Any]:
        return {
            "srtm_dir": str(self.srtm_dir),
            "srtm_tiles": self.list_srtm_tiles(),
            "cached_points": len(self._cache),
            "allow_online": self.allow_online,
        }

    def _lookup_local_srtm(self, lat: float, lon: float) -> Optional[float]:
        if not self.srtm_dir.exists():
            return None
        tname = srtm_tile_name(lat, lon)
        for cand in (self.srtm_dir / tname, self.srtm_dir / tname.upper(), self.srtm_dir / tname.lower()):
            if cand.exists():
                val = read_srtm_hgt_elevation(cand, lat, lon)
                if val is not None:
                    return val
        return None

    async def _fetch_online_batch(self, coords: list[tuple[float, float]]) -> Optional[list[float]]:
        if not self.allow_online or not coords:
            return None
        # 1. Open-Meteo Elevation API (Copernicus/SRTM 90m, up to 100 pts per GET)
        try:
            lats = ",".join(f"{lat:.5f}" for lat, _ in coords)
            lons = ",".join(f"{lon:.5f}" for _, lon in coords)
            resp = await self._http.get(
                "https://api.open-meteo.com/v1/elevation",
                params={"latitude": lats, "longitude": lons},
            )
            if resp.status_code == 200:
                elevs = resp.json().get("elevation")
                if isinstance(elevs, list) and len(elevs) == len(coords):
                    return [round(float(v), 1) for v in elevs]
        except Exception as exc:
            logger.debug("Open-Meteo elevation fetch failed: %s", exc)

        # 2. Fallback: Open-Topo-Data SRTM90m
        try:
            loc_str = "|".join(f"{lat:.5f},{lon:.5f}" for lat, lon in coords)
            resp = await self._http.get(
                "https://api.opentopodata.org/v1/srtm90m",
                params={"locations": loc_str},
            )
            if resp.status_code == 200:
                res = resp.json().get("results", [])
                if len(res) == len(coords):
                    return [round(float(item.get("elevation") or 0.0), 1) for item in res]
        except Exception as exc:
            logger.debug("Open-Topo-Data SRTM fetch failed: %s", exc)

        return None

    async def get_elevations(
        self, coords: list[tuple[float, float]]
    ) -> tuple[list[float], str]:
        """Resolve ground elevations (m ASL) for a list of (lat, lon) coordinates.

        Returns: (elevations_m, source_label)
        """
        n = len(coords)
        results: list[Optional[float]] = [None] * n
        sources_used: set[str] = set()
        missing_indices: list[int] = []

        for idx, (lat, lon) in enumerate(coords):
            # Tier 1: Local offline SRTM .hgt
            srtm_val = self._lookup_local_srtm(lat, lon)
            if srtm_val is not None:
                results[idx] = srtm_val
                sources_used.add("srtm-local")
                continue

            # Tier 2: Disk cache (4 decimals ~11m grid)
            key = f"{lat:.4f},{lon:.4f}"
            if key in self._cache:
                results[idx] = self._cache[key]
                sources_used.add("cache")
                continue

            missing_indices.append(idx)

        # Tier 3: Online DEM API batch fetch for missing coordinates
        if missing_indices and self.allow_online:
            batch_coords = [coords[i] for i in missing_indices]
            fetched = await self._fetch_online_batch(batch_coords)
            if fetched is not None:
                for idx, elev in zip(missing_indices, fetched):
                    results[idx] = elev
                    lat, lon = coords[idx]
                    self._cache[f"{lat:.4f},{lon:.4f}"] = elev
                sources_used.add("srtm-online")
                self._save_cache()

        # Tier 4: Safe flat-earth fallback for any unresolved point
        final_elevs: list[float] = []
        for val in results:
            if val is None:
                final_elevs.append(0.0)
                sources_used.add("flat-fallback")
            else:
                final_elevs.append(val)

        if not sources_used:
            src_label = "flat-fallback"
        elif "srtm-local" in sources_used and len(sources_used) == 1:
            src_label = "srtm-local"
        elif "flat-fallback" in sources_used and len(sources_used) == 1:
            src_label = "flat-fallback"
        else:
            src_label = "+".join(sorted(sources_used))
        return final_elevs, src_label


def evaluate_terrain_los_from_profile(
    lat1: float,
    lon1: float,
    rx_height_m: float,
    lat2: float,
    lon2: float,
    tx_height_m: float,
    freq_mhz: float,
    tx_power_dbm: float,
    sample_pts: list[tuple[float, float, float]],
    elevations_m: list[float],
    elevation_source: str,
) -> dict[str, Any]:
    """Compute exact 4/3-Earth Line-of-Sight, 1st Fresnel Zone clearance, and Knife-Edge diffraction."""
    total_m = sample_pts[-1][2] if sample_pts else 0.0
    total_km = total_m / 1000.0
    wavelength_m = SPEED_OF_LIGHT_M_S / (freq_mhz * 1e6)

    h1_ground = elevations_m[0]
    h2_ground = elevations_m[-1]
    h1_ant = h1_ground + rx_height_m
    h2_ant = h2_ground + tx_height_m

    profile_rows: list[dict[str, Any]] = []
    min_clearance_m = float("inf")
    min_fresnel_ratio = float("inf")
    max_nu = -10.0
    worst_obstacle: Optional[dict[str, Any]] = None

    for idx, ((lat, lon, d_m), ground_m) in enumerate(zip(sample_pts, elevations_m)):
        frac = (d_m / total_m) if total_m > 0 else 0.0
        los_m = h1_ant + (h2_ant - h1_ant) * frac
        # 4/3 Effective Earth Curvature Bulge
        d1 = d_m
        d2 = max(0.0, total_m - d_m)
        earth_bulge_m = (d1 * d2) / (2.0 * EFFECTIVE_EARTH_RADIUS_M) if total_m > 0 else 0.0
        eff_terrain_m = ground_m + earth_bulge_m

        # 1st Fresnel zone radius
        fresnel_r_m = math.sqrt((wavelength_m * d1 * d2) / total_m) if (total_m > 0 and d1 > 0 and d2 > 0) else 0.0
        clearance_m = los_m - eff_terrain_m

        # Only check intermediate points (strictly between station and target) for obstruction
        if 0 < idx < len(sample_pts) - 1 and d1 > 1.0 and d2 > 1.0:
            fresnel_ratio = clearance_m / max(fresnel_r_m, 0.1)
            nu = -clearance_m * math.sqrt((2.0 / wavelength_m) * (1.0 / d1 + 1.0 / d2))
            if nu > max_nu:
                max_nu = nu
                worst_obstacle = {
                    "lat": lat,
                    "lon": lon,
                    "mgrs": wgs84_to_mgrs(lat, lon),
                    "dist_km": round(d_m / 1000.0, 2),
                    "ground_m": round(ground_m, 1),
                    "eff_terrain_m": round(eff_terrain_m, 1),
                    "los_m": round(los_m, 1),
                    "clearance_m": round(clearance_m, 1),
                    "fresnel_r_m": round(fresnel_r_m, 1),
                    "fresnel_clearance_pct": round(fresnel_ratio * 100.0, 1),
                    "nu": round(nu, 2),
                }
            if clearance_m < min_clearance_m:
                min_clearance_m = clearance_m
            if fresnel_ratio < min_fresnel_ratio:
                min_fresnel_ratio = fresnel_ratio

        profile_rows.append(
            {
                "dist_km": round(d_m / 1000.0, 3),
                "lat": lat,
                "lon": lon,
                "ground_m": round(ground_m, 1),
                "eff_terrain_m": round(eff_terrain_m, 1),
                "los_m": round(los_m, 1),
                "fresnel_low_m": round(los_m - 0.6 * fresnel_r_m, 1),
                "fresnel_high_m": round(los_m + 0.6 * fresnel_r_m, 1),
                "clearance_m": round(clearance_m, 1),
            }
        )

    if min_clearance_m == float("inf"):
        min_clearance_m = 0.0
        min_fresnel_ratio = 1.0
        max_nu = -5.0

    diff_loss_db = knife_edge_diffraction_loss_db(max_nu)
    fspl_db = 20.0 * math.log10(max(total_km, 0.05)) + 20.0 * math.log10(freq_mhz) + 32.44
    rx_freespace_dbm = round(tx_power_dbm - fspl_db, 1)
    rx_terrain_dbm = round(tx_power_dbm - fspl_db - diff_loss_db, 1)

    if min_clearance_m < 0.0:
        los_status = "BLOCKED"
    elif min_fresnel_ratio < 0.6:
        los_status = "FRESNEL_PARTIAL"
    else:
        los_status = "CLEAR"

    return {
        "distance_km": round(total_km, 2),
        "azimuth_deg": round(initial_bearing_deg(lat1, lon1, lat2, lon2), 1),
        "freq_mhz": round(freq_mhz, 4),
        "elevation_source": elevation_source,
        "station_ground_m": round(h1_ground, 1),
        "station_ant_asl_m": round(h1_ant, 1),
        "target_ground_m": round(h2_ground, 1),
        "target_ant_asl_m": round(h2_ant, 1),
        "max_terrain_m": round(max(elevations_m), 1) if elevations_m else 0.0,
        "min_clearance_m": round(min_clearance_m, 1),
        "min_fresnel_pct": round(min_fresnel_ratio * 100.0, 1),
        "diffraction_loss_db": diff_loss_db,
        "fspl_db": round(fspl_db, 1),
        "rx_freespace_dbm": rx_freespace_dbm,
        "rx_terrain_dbm": rx_terrain_dbm,
        "los_status": los_status,
        "worst_obstacle": worst_obstacle,
        "profile": profile_rows,
    }


async def compute_station_terrain_profile(
    provider: TerrainElevationProvider,
    station_lat: float,
    station_lon: float,
    rx_height_m: float,
    target_lat: float,
    target_lon: float,
    tx_height_m: float,
    freq_mhz: float,
    tx_power_dbm: float = 37.0,
    num_samples: int = 40,
) -> dict[str, Any]:
    """Fetch terrain elevation along station -> target and evaluate Fresnel & mountain blockage."""
    sample_pts = sample_path_points(station_lat, station_lon, target_lat, target_lon, num_samples=num_samples)
    coords = [(lat, lon) for lat, lon, _ in sample_pts]
    elevs, src = await provider.get_elevations(coords)
    return evaluate_terrain_los_from_profile(
        lat1=station_lat,
        lon1=station_lon,
        rx_height_m=rx_height_m,
        lat2=target_lat,
        lon2=target_lon,
        tx_height_m=tx_height_m,
        freq_mhz=freq_mhz,
        tx_power_dbm=tx_power_dbm,
        sample_pts=sample_pts,
        elevations_m=elevs,
        elevation_source=src,
    )
