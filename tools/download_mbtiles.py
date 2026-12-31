#!/usr/bin/env python3
"""Offline MBTiles Map Downloader for KrakenDF Web Dashboard & ATAK.

Generates standard MBTiles 1.3 SQLite archives (with TMS Y-flip) that work
out-of-the-box in both:
  1. KrakenDF Central Server (upload via Setup -> Offline Map Tiles, or put in data/maps/)
  2. ATAK Android (copy .mbtiles to /sdcard/atak/imagery/mobile/)

Examples:
  # Dry-run estimate for Bangkok (15 km radius, zoom 10-15)
  python tools/download_mbtiles.py --preset bangkok --radius-km 15 --min-zoom 10 --max-zoom 15 --dry-run

  # Download Dark Tactical map for Chiang Mai
  python tools/download_mbtiles.py --preset chiangmai --radius-km 20 --min-zoom 10 --max-zoom 15 \
      --source carto-dark --output data/maps/chiangmai_dark.mbtiles

  # Download Satellite imagery around custom coordinates for ATAK
  python tools/download_mbtiles.py --lat 13.7563 --lon 100.5018 --radius-km 10 \
      --min-zoom 11 --max-zoom 16 --source esri-sat --output data/maps/bkk_sat.mbtiles
"""

from __future__ import annotations

import argparse
import asyncio
import math
from pathlib import Path
import sqlite3
import sys
import time
from typing import Iterable, Optional

import httpx

TILE_SOURCES: dict[str, dict[str, str]] = {
    "carto-dark": {
        "name": "CartoDB DarkMatter (Tactical Dark)",
        "url": "https://a.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png",
        "format": "png",
        "attribution": "© OpenStreetMap contributors © CARTO",
    },
    "osm": {
        "name": "OpenStreetMap Standard",
        "url": "https://tile.openstreetmap.org/{z}/{x}/{y}.png",
        "format": "png",
        "attribution": "© OpenStreetMap contributors",
    },
    "esri-sat": {
        "name": "Esri World Imagery (Satellite)",
        "url": "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/tile/{z}/{y}/{x}",
        "format": "jpg",
        "attribution": "Tiles © Esri",
    },
    "topo": {
        "name": "OpenTopoMap (Terrain Contours)",
        "url": "https://a.tile.opentopomap.org/{z}/{x}/{y}.png",
        "format": "png",
        "attribution": "© OpenTopoMap (CC-BY-SA)",
    },
}

THAILAND_PRESETS: dict[str, tuple[str, float, float]] = {
    "bangkok": ("Bangkok Metro", 13.7563, 100.5018),
    "chiangmai": ("Chiang Mai", 18.7883, 98.9853),
    "khonkaen": ("Khon Kaen", 16.4419, 102.8360),
    "korat": ("Nakhon Ratchasima", 14.9799, 102.0978),
    "chonburi": ("Chonburi / Pattaya", 13.3611, 100.9847),
    "hatyai": ("Hat Yai / Songkhla", 7.0086, 100.4747),
    "phuket": ("Phuket", 7.8804, 98.3923),
    "ubon": ("Ubon Ratchathani", 15.2287, 104.8567),
}


def compute_bbox(lat: float, lon: float, radius_km: float) -> tuple[float, float, float, float]:
    """Return (min_lon, min_lat, max_lon, max_lat) bounding box around (lat, lon)."""
    d_lat = radius_km / 111.132
    cos_lat = max(0.05, math.cos(math.radians(lat)))
    d_lon = radius_km / (111.320 * cos_lat)
    min_lat = max(-85.0, lat - d_lat)
    max_lat = min(85.0, lat + d_lat)
    min_lon = max(-180.0, lon - d_lon)
    max_lon = min(180.0, lon + d_lon)
    return min_lon, min_lat, max_lon, max_lat


def latlon_to_tile_xy(lat: float, lon: float, zoom: int) -> tuple[int, int]:
    """Convert WGS84 (lat, lon) to slippy-map XYZ tile indices (x, y) at zoom z."""
    lat_c = max(-85.05112878, min(85.05112878, lat))
    n = 1 << zoom
    x = int((lon + 180.0) / 360.0 * n)
    lat_rad = math.radians(lat_c)
    y = int((1.0 - math.asinh(math.tan(lat_rad)) / math.pi) / 2.0 * n)
    return max(0, min(n - 1, x)), max(0, min(n - 1, y))


def enumerate_tiles(
    bbox: tuple[float, float, float, float], min_zoom: int, max_zoom: int
) -> list[tuple[int, int, int]]:
    """List all XYZ (z, x, y) tiles intersecting bbox across [min_zoom, max_zoom]."""
    min_lon, min_lat, max_lon, max_lat = bbox
    tiles: list[tuple[int, int, int]] = []
    for z in range(min_zoom, max_zoom + 1):
        x0, y0 = latlon_to_tile_xy(max_lat, min_lon, z)
        x1, y1 = latlon_to_tile_xy(min_lat, max_lon, z)
        xa, xb = min(x0, x1), max(x0, x1)
        ya, yb = min(y0, y1), max(y0, y1)
        for x in range(xa, xb + 1):
            for y in range(ya, yb + 1):
                tiles.append((z, x, y))
    return tiles


def xyz_to_tms_y(z: int, y: int) -> int:
    """Convert slippy-map XYZ y-index (top-left origin) to MBTiles TMS row (bottom-left origin)."""
    return (1 << z) - 1 - y


def create_mbtiles_db(
    output_path: Path,
    name: str,
    fmt: str,
    bbox: tuple[float, float, float, float],
    center: tuple[float, float, int],
    min_zoom: int,
    max_zoom: int,
    description: str = "",
    attribution: str = "",
) -> sqlite3.Connection:
    """Initialize (or open existing for resume) a valid MBTiles 1.3 SQLite database."""
    output_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(output_path))
    conn.execute("PRAGMA journal_mode=WAL;")
    conn.execute("PRAGMA synchronous=NORMAL;")
    conn.execute(
        "CREATE TABLE IF NOT EXISTS metadata (name TEXT PRIMARY KEY, value TEXT)"
    )
    conn.execute(
        """
        CREATE TABLE IF NOT EXISTS tiles (
            zoom_level INTEGER NOT NULL,
            tile_column INTEGER NOT NULL,
            tile_row INTEGER NOT NULL,
            tile_data BLOB NOT NULL,
            PRIMARY KEY (zoom_level, tile_column, tile_row)
        )
        """
    )
    conn.execute(
        "CREATE UNIQUE INDEX IF NOT EXISTS tile_index ON tiles (zoom_level, tile_column, tile_row)"
    )

    min_lon, min_lat, max_lon, max_lat = bbox
    c_lon, c_lat, c_zoom = center
    meta_rows = [
        ("name", name),
        ("type", "baselayer"),
        ("version", "1.3"),
        ("format", fmt),
        ("description", description or f"Offline map generated for KrakenDF & ATAK ({name})"),
        ("attribution", attribution),
        ("bounds", f"{min_lon:.6f},{min_lat:.6f},{max_lon:.6f},{max_lat:.6f}"),
        ("center", f"{c_lon:.6f},{c_lat:.6f},{c_zoom}"),
        ("minzoom", str(min_zoom)),
        ("maxzoom", str(max_zoom)),
    ]
    conn.executemany("INSERT OR REPLACE INTO metadata (name, value) VALUES (?, ?)", meta_rows)
    conn.commit()
    return conn


def insert_tile_xyz(conn: sqlite3.Connection, z: int, x: int, y: int, tile_data: bytes) -> None:
    """Store one XYZ tile into MBTiles using TMS Y-flip."""
    conn.execute(
        "INSERT OR REPLACE INTO tiles (zoom_level, tile_column, tile_row, tile_data) VALUES (?, ?, ?, ?)",
        (z, x, xyz_to_tms_y(z, y), sqlite3.Binary(tile_data)),
    )


def get_existing_xyz_tiles(conn: sqlite3.Connection) -> set[tuple[int, int, int]]:
    """Return set of (z, x, xyz_y) already present in the MBTiles file (for resume)."""
    existing: set[tuple[int, int, int]] = set()
    for z, x, tms_y in conn.execute("SELECT zoom_level, tile_column, tile_row FROM tiles"):
        existing.add((int(z), int(x), xyz_to_tms_y(int(z), int(tms_y))))
    return existing


async def download_tiles_to_mbtiles(
    output_path: Path,
    name: str,
    source_key: str,
    lat: float,
    lon: float,
    radius_km: float,
    min_zoom: int,
    max_zoom: int,
    concurrency: int = 4,
    delay_sec: float = 0.05,
    custom_url: Optional[str] = None,
) -> dict[str, int]:
    """Download tiles concurrently with polite rate limiting and write into MBTiles."""
    src = TILE_SOURCES[source_key]
    url_tpl = custom_url or src["url"]
    fmt = src["format"]
    bbox = compute_bbox(lat, lon, radius_km)
    all_tiles = enumerate_tiles(bbox, min_zoom, max_zoom)

    conn = create_mbtiles_db(
        output_path=output_path,
        name=name,
        fmt=fmt,
        bbox=bbox,
        center=(lon, lat, min(max_zoom, max(min_zoom, 12))),
        min_zoom=min_zoom,
        max_zoom=max_zoom,
        attribution=src["attribution"],
    )

    existing = get_existing_xyz_tiles(conn)
    pending = [t for t in all_tiles if t not in existing]
    total = len(all_tiles)
    skipped = len(all_tiles) - len(pending)
    downloaded = 0
    failed = 0

    print(f"Map      : {name} ({src['name']})")
    print(f"Output   : {output_path}")
    print(f"Zooms    : {min_zoom}..{max_zoom} | Tiles: {total} (cached: {skipped}, to fetch: {len(pending)})")

    if not pending:
        conn.close()
        return {"total": total, "skipped": skipped, "downloaded": 0, "failed": 0}

    sem = asyncio.Semaphore(max(1, min(12, concurrency)))
    batch_buf: list[tuple[int, int, int, bytes]] = []
    t_start = time.monotonic()

    async with httpx.AsyncClient(
        timeout=12.0,
        follow_redirects=True,
        headers={"User-Agent": "KrakenDF-ATAK-OfflineMap/0.2 (+https://github.com/phoolsak-ai/kraken-df-atak)"},
    ) as client:

        async def fetch_one(z: int, x: int, y: int) -> Optional[tuple[int, int, int, bytes]]:
            url = url_tpl.format(z=z, x=x, y=y)
            async with sem:
                for attempt in range(3):
                    try:
                        resp = await client.get(url)
                        if resp.status_code == 200 and resp.content:
                            if delay_sec > 0:
                                await asyncio.sleep(delay_sec)
                            return (z, x, y, resp.content)
                        if resp.status_code in {404, 204}:
                            return None
                    except Exception:
                        pass
                    await asyncio.sleep(0.4 * (attempt + 1))
                return None

        tasks = [asyncio.create_task(fetch_one(z, x, y)) for z, x, y in pending]
        done_cnt = 0
        for coro in asyncio.as_completed(tasks):
            res = await coro
            done_cnt += 1
            if res is not None:
                batch_buf.append(res)
                downloaded += 1
            else:
                failed += 1

            if len(batch_buf) >= 50 or done_cnt == len(pending):
                for z, x, y, data in batch_buf:
                    insert_tile_xyz(conn, z, x, y, data)
                conn.commit()
                batch_buf.clear()

            if done_cnt % 25 == 0 or done_cnt == len(pending):
                elapsed = max(0.1, time.monotonic() - t_start)
                rate = done_cnt / elapsed
                pct = (skipped + done_cnt) / max(1, total) * 100.0
                print(
                    f"\r  Progress: {pct:5.1f}% ({skipped + done_cnt}/{total}) | "
                    f"OK: {downloaded} | Fail: {failed} | {rate:.1f} tiles/s",
                    end="",
                    flush=True,
                )

    print("")
    conn.execute("PRAGMA wal_checkpoint(TRUNCATE);")
    conn.close()
    size_mb = output_path.stat().st_size / (1024 * 1024)
    print(f"Done! Saved {output_path} ({size_mb:.2f} MB)")
    return {"total": total, "skipped": skipped, "downloaded": downloaded, "failed": failed}


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="Download offline MBTiles map for KrakenDF Dashboard & ATAK."
    )
    p.add_argument(
        "--preset",
        choices=sorted(THAILAND_PRESETS.keys()),
        help="Thailand operating area preset (overrides --lat/--lon)",
    )
    p.add_argument("--lat", type=float, default=13.7563, help="Center latitude (default: Bangkok)")
    p.add_argument("--lon", type=float, default=100.5018, help="Center longitude (default: Bangkok)")
    p.add_argument("--radius-km", type=float, default=15.0, help="Radius around center in km (default: 15)")
    p.add_argument("--min-zoom", type=int, default=10, help="Minimum zoom level (default: 10)")
    p.add_argument("--max-zoom", type=int, default=14, help="Maximum zoom level (default: 14)")
    p.add_argument(
        "--source",
        choices=sorted(TILE_SOURCES.keys()),
        default="carto-dark",
        help="Basemap style (default: carto-dark)",
    )
    p.add_argument("--url", type=str, default=None, help="Optional custom XYZ tile URL template")
    p.add_argument("--name", type=str, default=None, help="Map display name in MBTiles metadata")
    p.add_argument("--output", type=str, default=None, help="Output .mbtiles path")
    p.add_argument("--concurrency", type=int, default=4, help="Concurrent downloads (default: 4)")
    p.add_argument("--delay", type=float, default=0.05, help="Per-tile polite delay in seconds")
    p.add_argument("--dry-run", action="store_true", help="Estimate tile count & file size without downloading")
    return p


def main(argv: Optional[Iterable[str]] = None) -> int:
    args = build_arg_parser().parse_args(list(argv) if argv is not None else None)
    lat, lon = args.lat, args.lon
    area_label = f"{lat:.4f},{lon:.4f}"
    slug = "custom"
    if args.preset:
        area_label, lat, lon = THAILAND_PRESETS[args.preset]
        slug = args.preset

    if args.min_zoom < 0 or args.max_zoom > 18 or args.min_zoom > args.max_zoom:
        print("[ERROR] Zoom levels must satisfy 0 <= min_zoom <= max_zoom <= 18", file=sys.stderr)
        return 2

    bbox = compute_bbox(lat, lon, args.radius_km)
    tiles = enumerate_tiles(bbox, args.min_zoom, args.max_zoom)
    est_kb = 22 if args.source == "esri-sat" else 14
    est_mb = len(tiles) * est_kb / 1024.0

    map_name = args.name or f"{area_label} ({args.source})"
    out_path = Path(args.output or f"data/maps/{slug}_{args.source}_z{args.min_zoom}-{args.max_zoom}.mbtiles")

    if args.dry_run:
        print(f"[DRY-RUN] Map     : {map_name}")
        print(f"[DRY-RUN] Center  : {lat:.5f}, {lon:.5f} (radius {args.radius_km} km)")
        print(f"[DRY-RUN] BBox    : {bbox[0]:.4f},{bbox[1]:.4f} -> {bbox[2]:.4f},{bbox[3]:.4f}")
        print(f"[DRY-RUN] Zooms   : {args.min_zoom}..{args.max_zoom}")
        print(f"[DRY-RUN] Tiles   : {len(tiles):,} tiles (~{est_mb:.1f} MB estimated)")
        print(f"[DRY-RUN] Output  : {out_path}")
        if len(tiles) > 15000:
            print("[WARN] Large download (>15,000 tiles). Consider lowering --max-zoom or --radius-km.")
        return 0

    asyncio.run(
        download_tiles_to_mbtiles(
            output_path=out_path,
            name=map_name,
            source_key=args.source,
            lat=lat,
            lon=lon,
            radius_km=args.radius_km,
            min_zoom=args.min_zoom,
            max_zoom=args.max_zoom,
            concurrency=args.concurrency,
            delay_sec=args.delay,
            custom_url=args.url,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
