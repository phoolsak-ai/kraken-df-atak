"""Realistic 3-station VHF/UHF KrakenSDR simulator (Fixed + Mobile stations, moving emitters, multipath)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import math
import random
from typing import Awaitable, Callable, Optional

from pydantic import BaseModel, Field

from kraken_df.fusion.geo import destination_point, haversine_m, initial_bearing_deg, wrap_angle_360
from kraken_df.models import AreaConfig, BearingReport, StationMode, recommended_uca_spacing_m


class SimStation(BaseModel):
    station_id: str
    callsign: str
    mode: StationMode = StationMode.FIXED
    lat: float
    lon: float
    heading_deg: float = 0.0
    speed_mps: float = 0.0
    orbit_center_lat: Optional[float] = None
    orbit_center_lon: Optional[float] = None
    orbit_radius_m: float = 0.0
    orbit_angle_deg: float = 0.0


class SimEmitter(BaseModel):
    emitter_id: str = "SIM-TX-1"
    label: str = "VHF Handheld"
    freq_mhz: float = 145.000
    lat: float = 13.7563
    lon: float = 100.5018
    tx_power_dbm: float = 37.0
    moving: bool = False
    speed_mps: float = 8.0
    course_deg: float = 65.0
    noise_sigma_deg: float = Field(default=2.2, ge=0.0, le=20.0)
    multipath_station_id: Optional[str] = None
    multipath_bias_deg: float = 35.0


class RFSimulator:
    """Generates live 3-station KrakenSDR BearingReports directly into the fusion pipeline."""

    def __init__(
        self,
        on_bearing: Callable[[BearingReport], Awaitable[None]],
        area: Optional[AreaConfig] = None,
    ) -> None:
        self._on_bearing = on_bearing
        self.running: bool = False
        self.tick_sec: float = 1.0
        self.tuned_freq_mhz: float = 145.000
        self.ant_spacing_m: float = recommended_uca_spacing_m(145.000)
        self._task: Optional[asyncio.Task[None]] = None

        self.stations: list[SimStation] = []
        self.emitter = SimEmitter(
            emitter_id="SIM-TX-1",
            label="VHF Target (145.000 MHz)",
            freq_mhz=145.000,
            lat=13.7580,
            lon=100.5180,
            moving=False,
            noise_sigma_deg=2.0,
        )
        self.multi_emitter_mode: bool = False
        self.single_station_drive: bool = False
        self.emitters: list[SimEmitter] = []
        self.mobile_solo_station = SimStation(
            station_id="kraken-solo",
            callsign="DF-SOLO-MOB",
            mode=StationMode.MOBILE,
            lat=13.7400,
            lon=100.5018,
            heading_deg=90.0,
            speed_mps=28.0,
            orbit_center_lat=13.7563,
            orbit_center_lon=100.5018,
            orbit_radius_m=1800.0,
            orbit_angle_deg=180.0,
        )

        if area is not None:
            self.recenter_area(area)
        else:
            # Default 3-station triangle around Bangkok (2 Fixed + 1 Mobile patrol vehicle)
            self.stations = [
                SimStation(
                    station_id="kraken-1",
                    callsign="DF-ALPHA",
                    mode=StationMode.FIXED,
                    lat=13.8150,
                    lon=100.4600,
                    heading_deg=0.0,
                ),
                SimStation(
                    station_id="kraken-2",
                    callsign="DF-BRAVO",
                    mode=StationMode.FIXED,
                    lat=13.8050,
                    lon=100.5850,
                    heading_deg=0.0,
                ),
                SimStation(
                    station_id="kraken-3",
                    callsign="DF-CHARLIE-MOB",
                    mode=StationMode.MOBILE,
                    lat=13.6950,
                    lon=100.5150,
                    heading_deg=90.0,
                    speed_mps=11.0,
                    orbit_center_lat=13.6950,
                    orbit_center_lon=100.5150,
                    orbit_radius_m=900.0,
                    orbit_angle_deg=0.0,
                ),
            ]
            self.emitters = [
                SimEmitter(
                    emitter_id="SIM-VHF-145",
                    label="VHF Ops (152.000 MHz)",
                    freq_mhz=152.000,
                    lat=13.7760,
                    lon=100.4960,
                    moving=False,
                    noise_sigma_deg=1.8,
                ),
                SimEmitter(
                    emitter_id="SIM-VHF-145-REF",
                    label="VHF 2m (145.000 MHz)",
                    freq_mhz=145.000,
                    lat=13.7720,
                    lon=100.4990,
                    moving=False,
                    noise_sigma_deg=1.8,
                ),
                SimEmitter(
                    emitter_id="SIM-UHF-433",
                    label="UHF ISM (433.920 MHz)",
                    freq_mhz=433.920,
                    lat=13.7420,
                    lon=100.5460,
                    moving=False,
                    noise_sigma_deg=1.8,
                ),
            ]

    def recenter_area(self, area: AreaConfig) -> None:
        """Position the 3 simulated stations in a balanced triangle around the chosen operating area."""
        # Circumradius for equilateral triangle of side length baseline_km: R = side / sqrt(3)
        radius_m = max(500.0, (area.baseline_km * 1000.0) / math.sqrt(3.0))
        s1_lat, s1_lon = destination_point(area.center_lat, area.center_lon, 315.0, radius_m)
        s2_lat, s2_lon = destination_point(area.center_lat, area.center_lon, 55.0, radius_m)
        s3_lat, s3_lon = destination_point(area.center_lat, area.center_lon, 180.0, radius_m)

        self.stations = [
            SimStation(
                station_id="kraken-1",
                callsign="DF-ALPHA",
                mode=StationMode.FIXED,
                lat=round(s1_lat, 6),
                lon=round(s1_lon, 6),
                heading_deg=0.0,
            ),
            SimStation(
                station_id="kraken-2",
                callsign="DF-BRAVO",
                mode=StationMode.FIXED,
                lat=round(s2_lat, 6),
                lon=round(s2_lon, 6),
                heading_deg=0.0,
            ),
            SimStation(
                station_id="kraken-3",
                callsign="DF-CHARLIE-MOB",
                mode=StationMode.MOBILE,
                lat=round(s3_lat, 6),
                lon=round(s3_lon, 6),
                heading_deg=90.0,
                speed_mps=11.0,
                orbit_center_lat=round(s3_lat, 6),
                orbit_center_lon=round(s3_lon, 6),
                orbit_radius_m=min(900.0, radius_m * 0.18),
                orbit_angle_deg=0.0,
            ),
        ]

        solo_radius = max(500.0, min(1800.0, radius_m * 0.45))
        solo_lat, solo_lon = destination_point(area.center_lat, area.center_lon, 180.0, solo_radius)
        self.mobile_solo_station = SimStation(
            station_id="kraken-solo",
            callsign="DF-SOLO-MOB",
            mode=StationMode.MOBILE,
            lat=round(solo_lat, 6),
            lon=round(solo_lon, 6),
            heading_deg=90.0,
            speed_mps=28.0,
            orbit_center_lat=round(area.center_lat, 6),
            orbit_center_lon=round(area.center_lon, 6),
            orbit_radius_m=solo_radius,
            orbit_angle_deg=180.0,
        )

        em_lat, em_lon = destination_point(area.center_lat, area.center_lon, 45.0, radius_m * 0.25)
        self.emitter.lat = round(em_lat, 6)
        self.emitter.lon = round(em_lon, 6)

        v1_lat, v1_lon = destination_point(area.center_lat, area.center_lon, 330.0, radius_m * 0.35)
        u1_lat, u1_lon = destination_point(area.center_lat, area.center_lon, 125.0, radius_m * 0.42)
        self.emitters = [
            SimEmitter(
                emitter_id="SIM-VHF-145",
                label="VHF 2m (145.000 MHz)",
                freq_mhz=145.000,
                lat=round(v1_lat, 6),
                lon=round(v1_lon, 6),
                moving=False,
                noise_sigma_deg=1.8,
            ),
            SimEmitter(
                emitter_id="SIM-UHF-433",
                label="UHF ISM (433.920 MHz)",
                freq_mhz=433.920,
                lat=round(u1_lat, 6),
                lon=round(u1_lon, 6),
                moving=False,
                noise_sigma_deg=1.8,
            ),
        ]

    def set_tuned_frequency(self, freq_mhz: float, ant_spacing_m: Optional[float] = None) -> None:
        self.tuned_freq_mhz = freq_mhz
        self.ant_spacing_m = ant_spacing_m or recommended_uca_spacing_m(freq_mhz)
        if not self.multi_emitter_mode:
            # Keep single simulated emitter synced so manual tuning immediately shows a target
            self.emitter.freq_mhz = freq_mhz
            band = "VHF" if freq_mhz < 300.0 else "UHF"
            self.emitter.label = f"{band} Target ({freq_mhz:.3f} MHz)"

    def set_multi_emitter_mode(
        self, enabled: bool, emitters: Optional[list[SimEmitter]] = None
    ) -> None:
        self.multi_emitter_mode = enabled
        if emitters is not None:
            self.emitters = emitters

    def set_single_station_drive(self, enabled: bool) -> None:
        self.single_station_drive = enabled

    def update_emitter(self, emitter: SimEmitter) -> None:
        self.emitter = emitter
        self.tuned_freq_mhz = emitter.freq_mhz

    def start(self) -> None:
        if self.running:
            return
        self.running = True
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        self.running = False
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None

    def _active_emitter(self) -> Optional[SimEmitter]:
        if not self.multi_emitter_mode:
            return self.emitter
        for em in self.emitters:
            if abs(em.freq_mhz - self.tuned_freq_mhz) <= 0.05:
                return em
        return None

    def _active_stations(self) -> list[SimStation]:
        return [self.mobile_solo_station] if self.single_station_drive else self.stations

    def _step_kinematics(self, dt: float) -> None:
        # Move mobile station(s) along a smooth patrol loop
        for st in self._active_stations():
            if st.mode == StationMode.MOBILE and st.orbit_radius_m > 0 and st.orbit_center_lat is not None:
                angular_speed_deg = math.degrees(st.speed_mps / st.orbit_radius_m)
                st.orbit_angle_deg = (st.orbit_angle_deg + angular_speed_deg * dt) % 360.0
                new_lat, new_lon = destination_point(
                    st.orbit_center_lat,
                    st.orbit_center_lon,
                    st.orbit_angle_deg,
                    st.orbit_radius_m,
                )
                st.heading_deg = (st.orbit_angle_deg + 90.0) % 360.0
                st.lat, st.lon = round(new_lat, 6), round(new_lon, 6)

        # Optionally move active emitter(s)
        emitters_to_move = self.emitters if self.multi_emitter_mode else [self.emitter]
        for em in emitters_to_move:
            if em.moving and em.speed_mps > 0:
                new_lat, new_lon = destination_point(
                    em.lat,
                    em.lon,
                    em.course_deg,
                    em.speed_mps * dt,
                )
                em.lat = round(new_lat, 6)
                em.lon = round(new_lon, 6)
                em.course_deg = (em.course_deg + 4.0 * dt) % 360.0

    async def step_once(self) -> list[BearingReport]:
        """Generate one synchronized batch of station bearings (3-station or 1-Kraken solo drive)."""
        self._step_kinematics(self.tick_sec)
        active = self._active_emitter()
        if active is None:
            # Quiet channel in multi-emitter scan mode (below squelch)
            return []

        now = datetime.now(timezone.utc)
        reports: list[BearingReport] = []

        for st in self._active_stations():
            true_az = initial_bearing_deg(st.lat, st.lon, active.lat, active.lon)
            dist_m = max(haversine_m(st.lat, st.lon, active.lat, active.lon), 50.0)

            # Simple free-space-inspired received power estimate
            fspl_db = 20.0 * math.log10(dist_m / 1000.0) + 20.0 * math.log10(active.freq_mhz) + 32.44
            rx_power_db = max(-92.0, min(-12.0, active.tx_power_dbm - fspl_db + 28.0 + random.gauss(0, 1.2)))

            # Bearing noise + optional simulated multipath on one station
            noise = random.gauss(0.0, active.noise_sigma_deg)
            bias = 0.0
            confidence = max(1.8, min(14.0, 11.0 - (dist_m / 6000.0) + random.gauss(0, 0.8)))
            if active.multipath_station_id == st.station_id:
                bias = active.multipath_bias_deg
                confidence = max(1.8, confidence * 0.45)

            measured_true = wrap_angle_360(true_az + noise + bias)
            doa_rel = wrap_angle_360(measured_true - st.heading_deg)

            rep = BearingReport(
                station_id=st.station_id,
                callsign=st.callsign,
                timestamp=now,
                mode=st.mode,
                lat=st.lat,
                lon=st.lon,
                alt_m=15.0,
                heading_deg=round(st.heading_deg, 1),
                speed_mps=st.speed_mps if st.mode == StationMode.MOBILE else 0.0,
                freq_mhz=round(active.freq_mhz, 4),
                doa_relative_deg=round(doa_rel, 2),
                true_bearing_deg=round(measured_true, 2),
                confidence=round(confidence, 2),
                power_db=round(rx_power_db, 1),
                ant_spacing_m=self.ant_spacing_m,
                gps_fix=True,
                time_source="GPS+PPS" if st.mode == StationMode.FIXED else "GPS",
                chrony_offset_ms=round(random.gauss(0.0, 2.5), 2),
                cal_offset_deg=0.0,
                cpu_temp_c=round(51.0 + random.uniform(-2.0, 4.5), 1),
                cpu_load_pct=round(36.0 + random.uniform(-6.0, 12.0), 1),
                mem_used_pct=round(44.0 + random.uniform(-3.0, 5.0), 1),
                uptime_sec=3600.0,
            )
            reports.append(rep)
            await self._on_bearing(rep)

        return reports

    async def _loop(self) -> None:
        while self.running:
            try:
                await self.step_once()
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(self.tick_sec)

    def state_dict(self) -> dict:
        return {
            "running": self.running,
            "tuned_freq_mhz": self.tuned_freq_mhz,
            "ant_spacing_m": self.ant_spacing_m,
            "multi_emitter_mode": self.multi_emitter_mode,
            "single_station_drive": self.single_station_drive,
            "emitter": self.emitter.model_dump(),
            "emitters": [e.model_dump() for e in self.emitters],
            "stations": [s.model_dump() for s in self._active_stations()],
        }
