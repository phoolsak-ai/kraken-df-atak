"""SQLite storage for logging confirmed target fixes and exporting GeoJSON."""

from __future__ import annotations

from pathlib import Path
import sqlite3
from typing import Any

from kraken_df.models import TargetTrack


class DetectionStore:
    """Lightweight SQLite store for historical RF emitter fixes with WAL mode & retention cap."""

    def __init__(
        self,
        db_path: str = "data/kraken_df.db",
        max_rows: int = 100_000,
        prune_every: int = 500,
    ) -> None:
        self.db_path = Path(db_path)
        self.max_rows = max(100, int(max_rows))
        self.prune_every = max(1, int(prune_every))
        self._inserts_since_prune: int = 0
        if str(db_path) != ":memory:":
            self.db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(self.db_path), check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._init_schema()

    def _init_schema(self) -> None:
        if str(self.db_path) != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL;")
            self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute(
            """
            CREATE TABLE IF NOT EXISTS target_fixes (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                timestamp TEXT NOT NULL,
                track_id TEXT NOT NULL,
                callsign TEXT NOT NULL,
                band TEXT NOT NULL,
                freq_mhz REAL NOT NULL,
                lat REAL NOT NULL,
                lon REAL NOT NULL,
                cep_m REAL NOT NULL,
                semi_major_m REAL NOT NULL,
                semi_minor_m REAL NOT NULL,
                ellipse_angle_deg REAL NOT NULL,
                gdop REAL NOT NULL,
                rms_residual_deg REAL NOT NULL,
                num_stations INTEGER NOT NULL,
                max_power_db REAL NOT NULL
            )
            """
        )
        self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_target_fixes_ts ON target_fixes(timestamp)"
        )
        self._conn.commit()

    def prune_old_rows(self) -> int:
        """Delete oldest rows exceeding self.max_rows to bound disk growth."""
        cur = self._conn.execute(
            """
            DELETE FROM target_fixes
            WHERE id NOT IN (
                SELECT id FROM target_fixes ORDER BY id DESC LIMIT ?
            )
            """,
            (self.max_rows,),
        )
        deleted = cur.rowcount if cur.rowcount is not None and cur.rowcount > 0 else 0
        if deleted:
            self._conn.commit()
        return deleted

    def record_track(self, track: TargetTrack) -> None:
        self._conn.execute(
            """
            INSERT INTO target_fixes (
                timestamp, track_id, callsign, band, freq_mhz,
                lat, lon, cep_m, semi_major_m, semi_minor_m, ellipse_angle_deg,
                gdop, rms_residual_deg, num_stations, max_power_db
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            """,
            (
                track.last_seen.isoformat(),
                track.track_id,
                track.callsign,
                track.band.value,
                track.freq_mhz,
                track.lat,
                track.lon,
                track.ellipse.cep_m,
                track.ellipse.semi_major_m,
                track.ellipse.semi_minor_m,
                track.ellipse.angle_deg,
                track.gdop,
                track.rms_residual_deg,
                track.num_stations,
                track.max_power_db,
            ),
        )
        self._inserts_since_prune += 1
        if self._inserts_since_prune >= self.prune_every:
            self._inserts_since_prune = 0
            self.prune_old_rows()
        self._conn.commit()

    def recent_fixes(self, limit: int = 100) -> list[dict[str, Any]]:
        cur = self._conn.execute(
            "SELECT * FROM target_fixes ORDER BY id DESC LIMIT ?", (limit,)
        )
        return [dict(row) for row in cur.fetchall()]

    def export_geojson(self, limit: int = 500) -> dict[str, Any]:
        rows = self.recent_fixes(limit=limit)
        features = []
        for r in rows:
            features.append(
                {
                    "type": "Feature",
                    "geometry": {
                        "type": "Point",
                        "coordinates": [r["lon"], r["lat"]],
                    },
                    "properties": {
                        "timestamp": r["timestamp"],
                        "track_id": r["track_id"],
                        "callsign": r["callsign"],
                        "band": r["band"],
                        "freq_mhz": r["freq_mhz"],
                        "cep_m": r["cep_m"],
                        "gdop": r["gdop"],
                        "num_stations": r["num_stations"],
                        "max_power_db": r["max_power_db"],
                    },
                }
            )
        return {"type": "FeatureCollection", "features": features}

    def close(self) -> None:
        self._conn.close()
