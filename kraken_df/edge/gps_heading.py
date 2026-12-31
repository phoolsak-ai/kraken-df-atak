"""Station pose provider supporting Fixed coordinates and Mobile GPS/gpsd/Compass heading."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
import json
import logging
from typing import Optional

from kraken_df.edge.kraken_client import KrakenDoaReading
from kraken_df.models import StationMode

logger = logging.getLogger(__name__)


@dataclass
class StationPose:
    lat: float
    lon: float
    alt_m: float = 0.0
    heading_deg: float = 0.0
    speed_mps: float = 0.0
    has_gps_lock: bool = False


class PoseProvider:
    """Provides current station position & heading for Fixed or Mobile KrakenSDR nodes."""

    def __init__(
        self,
        mode: StationMode = StationMode.FIXED,
        fixed_lat: float = 13.7563,
        fixed_lon: float = 100.5018,
        fixed_alt_m: float = 0.0,
        fixed_heading_deg: float = 0.0,
        gps_source: str = "kraken",
        gpsd_host: str = "127.0.0.1",
        gpsd_port: int = 2947,
    ) -> None:
        self.mode = mode
        self.gps_source = gps_source
        self.gpsd_host = gpsd_host
        self.gpsd_port = gpsd_port

        self._pose = StationPose(
            lat=fixed_lat,
            lon=fixed_lon,
            alt_m=fixed_alt_m,
            heading_deg=fixed_heading_deg % 360.0,
            speed_mps=0.0,
            has_gps_lock=(mode == StationMode.FIXED),
        )
        self._gpsd_task: Optional[asyncio.Task[None]] = None
        self._stop = False

    def start(self) -> None:
        if self.mode == StationMode.MOBILE and self.gps_source == "gpsd":
            self._stop = False
            self._gpsd_task = asyncio.create_task(self._gpsd_loop())

    async def stop(self) -> None:
        self._stop = True
        if self._gpsd_task:
            self._gpsd_task.cancel()
            try:
                await self._gpsd_task
            except asyncio.CancelledError:
                pass

    async def _gpsd_loop(self) -> None:
        """Read live TPV JSON packets from local gpsd daemon (port 2947)."""
        while not self._stop:
            try:
                reader, writer = await asyncio.open_connection(self.gpsd_host, self.gpsd_port)
                writer.write(b'?WATCH={"enable":true,"json":true}\n')
                await writer.drain()
                logger.info("Connected to gpsd at %s:%d", self.gpsd_host, self.gpsd_port)

                while not self._stop:
                    line = await reader.readline()
                    if not line:
                        break
                    try:
                        msg = json.loads(line.decode("utf-8", errors="ignore"))
                    except ValueError:
                        continue
                    if not isinstance(msg, dict):
                        continue
                    if msg.get("class") == "TPV" and msg.get("mode", 0) >= 2:
                        lat = msg.get("lat")
                        lon = msg.get("lon")
                        if lat is not None and lon is not None:
                            self._pose.lat = float(lat)
                            self._pose.lon = float(lon)
                            self._pose.alt_m = float(msg.get("altHAE", msg.get("alt", self._pose.alt_m)))
                            self._pose.speed_mps = float(msg.get("speed", 0.0))
                            # Only update GPS course heading when moving (> 0.8 m/s) to avoid spin when stopped
                            if self._pose.speed_mps > 0.8 and msg.get("track") is not None:
                                self._pose.heading_deg = float(msg["track"]) % 360.0
                            self._pose.has_gps_lock = True

                writer.close()
                await writer.wait_closed()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("gpsd connection error (%s), retrying in 5s...", exc)
                await asyncio.sleep(5.0)

    def update_from_kraken(self, reading: KrakenDoaReading) -> None:
        """Update mobile pose from krakensdr_doa GPS/compass fields if configured."""
        if self.mode != StationMode.MOBILE or self.gps_source != "kraken":
            return
        if reading.gps_lat is not None and reading.gps_lon is not None:
            self._pose.lat = reading.gps_lat
            self._pose.lon = reading.gps_lon
            self._pose.has_gps_lock = True
        if reading.compass_heading_deg is not None:
            self._pose.heading_deg = reading.compass_heading_deg % 360.0
        elif reading.gps_heading_deg is not None:
            self._pose.heading_deg = reading.gps_heading_deg % 360.0

    def get_pose(self) -> StationPose:
        return self._pose


def compute_true_bearing(
    doa_relative_deg: float,
    station_heading_deg: float,
    cal_offset_deg: float = 0.0,
    magnetic_declination_deg: float = 0.0,
) -> float:
    """Convert antenna-relative clockwise DoA to True North azimuth (0-360 deg)."""
    return (doa_relative_deg + station_heading_deg + cal_offset_deg + magnetic_declination_deg) % 360.0
