"""Offline-first Map Tile Server supporting MBTiles (.mbtiles), Disk Tile Cache, and Tactical Grid fallback."""

from __future__ import annotations

import logging
from pathlib import Path
import sqlite3
from typing import Any, Optional

import httpx

logger = logging.getLogger("kraken_df.tiles")

UPSTREAM_TILE_URL = "https://a.basemaps.cartocdn.com/dark_all/{z}/{x}/{y}.png"

TACTICAL_OFFLINE_SVG = (
    '<svg xmlns="http://www.w3.org/2000/svg" width="256" height="256">'
    '<rect width="256" height="256" fill="#0d1520"/>'
    '<path d="M 64 0 V 256 M 128 0 V 256 M 192 0 V 256 M 0 64 H 256 M 0 128 H 256 M 0 192 H 256" '
    'stroke="#172536" stroke-width="1"/>'
    '<rect width="256" height="256" fill="none" stroke="#1f3349" stroke-width="1"/>'
    '<text x="8" y="18" fill="#35506d" font-family="monospace" font-size="10">OFFLINE GRID z={z} {x}/{y}</text>'
    "</svg>"
)


class OfflineTileServer:
    """Serves Leaflet XYZ map tiles with 3-tier offline resilience:

    1. Local MBTiles (.mbtiles SQLite archive — standard QGIS/MobAC/ATAK offline map format)
    2. Local disk cache (data/tiles/{z}/{x}/{y}.png)
    3. Optional online CartoDB DarkMatter fetch + automatic cache to disk
    4. Clean tactical dark SVG grid fallback when completely offline
    """

    def __init__(
        self,
        mbtiles_path: Optional[str] = None,
        cache_dir: str = "data/tiles",
        allow_online_fetch: bool = True,
    ) -> None:
        self.cache_dir = Path(cache_dir)
        self.allow_online_fetch = allow_online_fetch
        self.mbtiles_path: Optional[Path] = None
        self._mbtiles_conn: Optional[sqlite3.Connection] = None
        self._mbtiles_meta: dict[str, str] = {}
        self._http = httpx.AsyncClient(
            timeout=4.0,
            headers={"User-Agent": "KrakenDF-ATAK/0.2"},
        )
        if mbtiles_path:
            self.load_mbtiles(mbtiles_path)

    def load_mbtiles(self, path: str | Path) -> dict[str, Any]:
        p = Path(path)
        if not p.exists():
            raise FileNotFoundError(f"MBTiles file not found: {p}")
        self.close_mbtiles()
        conn = sqlite3.connect(str(p), check_same_thread=False)
        meta: dict[str, str] = {}
        try:
            for k, v in conn.execute("SELECT name, value FROM metadata"):
                meta[str(k)] = str(v)
        except sqlite3.Error:
            pass
        self._mbtiles_conn = conn
        self.mbtiles_path = p
        self._mbtiles_meta = meta
        logger.info("Loaded offline MBTiles map: %s (%s)", p, meta.get("name", "unnamed"))
        return self.status_dict()

    def close_mbtiles(self) -> None:
        if self._mbtiles_conn is not None:
            try:
                self._mbtiles_conn.close()
            except Exception:
                pass
            self._mbtiles_conn = None
        self.mbtiles_path = None
        self._mbtiles_meta = {}

    async def close(self) -> None:
        self.close_mbtiles()
        await self._http.aclose()

    def _read_from_mbtiles(self, z: int, x: int, y: int) -> Optional[tuple[bytes, str]]:
        if self._mbtiles_conn is None:
            return None
        # MBTiles uses TMS Y-origin (bottom-left); Leaflet XYZ uses top-left
        tms_y = (1 << z) - 1 - y
        try:
            cur = self._mbtiles_conn.execute(
                "SELECT tile_data FROM tiles WHERE zoom_level=? AND tile_column=? AND tile_row=?",
                (z, x, tms_y),
            )
            row = cur.fetchone()
            if row and row[0]:
                data = bytes(row[0])
                fmt = self._mbtiles_meta.get("format", "png").lower()
                ctype = "image/jpeg" if fmt in {"jpg", "jpeg"} else "image/png"
                if data.startswith(b"\xff\xd8"):
                    ctype = "image/jpeg"
                elif data.startswith(b"\x89PNG"):
                    ctype = "image/png"
                return data, ctype
        except sqlite3.Error:
            pass
        return None

    async def get_tile(self, z: int, x: int, y: int) -> tuple[bytes, str, str]:
        """Return (tile_bytes, content_type, source_tag)."""
        # 1. Local MBTiles
        mb = self._read_from_mbtiles(z, x, y)
        if mb is not None:
            return mb[0], mb[1], "mbtiles"

        # 2. Local Disk Cache
        tile_file = self.cache_dir / str(z) / str(x) / f"{y}.png"
        if tile_file.exists():
            return tile_file.read_bytes(), "image/png", "cache"

        # 3. Online fetch + auto-cache for future offline ops
        if self.allow_online_fetch:
            try:
                url = UPSTREAM_TILE_URL.format(z=z, x=x, y=y)
                resp = await self._http.get(url)
                if resp.status_code == 200 and resp.content:
                    try:
                        tile_file.parent.mkdir(parents=True, exist_ok=True)
                        tile_file.write_bytes(resp.content)
                    except OSError:
                        pass
                    return resp.content, resp.headers.get("content-type", "image/png"), "online-cached"
            except Exception:
                pass

        # 4. Crisp dark tactical SVG grid fallback
        svg = TACTICAL_OFFLINE_SVG.format(z=z, x=x, y=y).encode("utf-8")
        return svg, "image/svg+xml", "offline-grid"

    def status_dict(self) -> dict[str, Any]:
        cached_count = 0
        if self.cache_dir.exists():
            try:
                cached_count = sum(1 for _ in self.cache_dir.rglob("*.png"))
            except Exception:
                cached_count = 0
        return {
            "mbtiles_loaded": self._mbtiles_conn is not None,
            "mbtiles_path": str(self.mbtiles_path) if self.mbtiles_path else None,
            "mbtiles_name": self._mbtiles_meta.get("name"),
            "cache_dir": str(self.cache_dir),
            "cached_tiles": cached_count,
            "allow_online_fetch": self.allow_online_fetch,
        }
