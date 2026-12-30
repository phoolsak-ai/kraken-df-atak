"""Multi-station bearing buffer, real-time fusion, and emitter track manager."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from kraken_df.edge.timesync import classify_time_sync
from kraken_df.fusion.geo import haversine_m
from kraken_df.fusion.kalman import TargetKalmanFilter
from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.fusion.triangulator import triangulate_bearings
from kraken_df.models import (
    BearingReport,
    FusionConfig,
    StationStatus,
    TargetFix,
    TargetTrack,
    TimeSyncQuality,
    TrackState,
)


def _ensure_utc(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


class FusionTracker:
    """Ingests live BearingReports from KrakenSDR nodes, triangulates, and maintains tracks."""

    def __init__(self, config: Optional[FusionConfig] = None) -> None:
        self.config = config or FusionConfig()
        self.stations: dict[str, StationStatus] = {}
        self._station_clock_offset_ms: dict[str, float] = {}
        self._station_rtt_ms: dict[str, float] = {}
        self._station_time_source: dict[str, str] = {}
        self._station_gps_fix: dict[str, bool] = {}
        # Latest bearing report per station
        self._recent_bearings: dict[str, BearingReport] = {}
        self.tracks: dict[str, TargetTrack] = {}
        self._kalman_filters: dict[str, TargetKalmanFilter] = {}
        self._track_seq: int = 0

    def update_config(self, config: FusionConfig) -> None:
        self.config = config

    def register_station(self, status: StationStatus) -> None:
        self.stations[status.station_id] = status
        if status.time_source and status.time_source != "UNKNOWN":
            self._station_time_source[status.station_id] = status.time_source
        self._station_gps_fix[status.station_id] = status.gps_fix

    def set_station_ws_connected(self, station_id: str, connected: bool) -> None:
        st = self.stations.get(station_id)
        if st:
            st.ws_connected = connected
            if connected:
                st.online = True

    def update_station_timesync(
        self,
        station_id: str,
        clock_offset_ms: float,
        rtt_ms: Optional[float] = None,
        time_source: Optional[str] = None,
        gps_fix: Optional[bool] = None,
    ) -> Optional[StationStatus]:
        """Record NTP-style measured clock offset (station_clock - server_clock) for a station."""
        self._station_clock_offset_ms[station_id] = round(clock_offset_ms, 2)
        if rtt_ms is not None:
            self._station_rtt_ms[station_id] = round(rtt_ms, 2)
        if time_source:
            self._station_time_source[station_id] = time_source
        if gps_fix is not None:
            self._station_gps_fix[station_id] = gps_fix

        quality = classify_time_sync(
            clock_offset_ms,
            warn_ms=self.config.clock_drift_warn_ms,
            compensate_ms=self.config.clock_drift_compensate_ms,
        )
        compensated = (
            self.config.auto_compensate_clock_drift
            and abs(clock_offset_ms) >= self.config.clock_drift_compensate_ms
        )

        st = self.stations.get(station_id)
        if st is not None:
            st.clock_offset_ms = round(clock_offset_ms, 2)
            if rtt_ms is not None:
                st.rtt_ms = round(rtt_ms, 2)
            if time_source:
                st.time_source = time_source
            if gps_fix is not None:
                st.gps_fix = gps_fix
            st.time_sync_quality = quality
            st.clock_compensated = compensated
        return st

    def ingest_bearing(
        self, report: BearingReport, server_now: Optional[datetime] = None
    ) -> Optional[TargetTrack]:
        """Store a new station bearing (with auto clock-drift compensation) and attempt triangulation."""
        raw_ts = _ensure_utc(report.timestamp)
        srv_now = _ensure_utc(server_now or datetime.now(timezone.utc))

        # Determine active clock offset: prefer WS NTP measurement; fall back to passive arrival delta
        measured_offset = self._station_clock_offset_ms.get(report.station_id)
        if measured_offset is None:
            passive_offset_ms = (raw_ts - srv_now).total_seconds() * 1000.0
            measured_offset = round(passive_offset_ms, 2)

        quality = classify_time_sync(
            measured_offset,
            warn_ms=self.config.clock_drift_warn_ms,
            compensate_ms=self.config.clock_drift_compensate_ms,
        )
        compensated = False
        effective_ts = raw_ts
        if (
            self.config.auto_compensate_clock_drift
            and abs(measured_offset) >= self.config.clock_drift_compensate_ms
        ):
            # Subtract (station_clock - server_clock) to align station bearing to server UTC
            effective_ts = raw_ts - timedelta(milliseconds=measured_offset)
            compensated = True

        report = report.model_copy(update={"timestamp": effective_ts})

        # Update station live status
        prev = self.stations.get(report.station_id)
        callsign = report.callsign or (prev.callsign if prev else report.station_id.upper())
        time_src = (
            report.time_source
            or self._station_time_source.get(report.station_id)
            or (prev.time_source if prev else "UNKNOWN")
        )
        gps_fix = (
            report.gps_fix
            if report.gps_fix is not None
            else self._station_gps_fix.get(report.station_id, prev.gps_fix if prev else False)
        )
        self.stations[report.station_id] = StationStatus(
            station_id=report.station_id,
            callsign=callsign,
            mode=report.mode,
            online=True,
            lat=report.lat,
            lon=report.lon,
            mgrs=wgs84_to_mgrs(report.lat, report.lon),
            alt_m=report.alt_m,
            heading_deg=report.heading_deg,
            cal_offset_deg=(
                report.cal_offset_deg
                if report.cal_offset_deg is not None
                else (prev.cal_offset_deg if prev else 0.0)
            ),
            speed_mps=report.speed_mps,
            freq_mhz=report.freq_mhz,
            ant_spacing_m=report.ant_spacing_m or (prev.ant_spacing_m if prev else 0.30),
            last_bearing_deg=report.true_bearing_deg,
            last_confidence=report.confidence,
            last_power_db=report.power_db,
            last_seen=effective_ts,
            reports_count=(prev.reports_count + 1) if prev else 1,
            ws_connected=prev.ws_connected if prev else False,
            gps_fix=gps_fix,
            time_source=time_src,
            clock_offset_ms=measured_offset,
            rtt_ms=self._station_rtt_ms.get(report.station_id, prev.rtt_ms if prev else None),
            time_sync_quality=quality,
            clock_compensated=compensated,
            cpu_temp_c=report.cpu_temp_c if report.cpu_temp_c is not None else (prev.cpu_temp_c if prev else None),
            cpu_load_pct=report.cpu_load_pct if report.cpu_load_pct is not None else (prev.cpu_load_pct if prev else None),
            mem_used_pct=report.mem_used_pct if report.mem_used_pct is not None else (prev.mem_used_pct if prev else None),
            uptime_sec=report.uptime_sec if report.uptime_sec is not None else (prev.uptime_sec if prev else None),
        )

        # Save latest bearing per station
        self._recent_bearings[report.station_id] = report

        # Collect matching recent bearings within symmetric time window and frequency tolerance
        candidates: list[BearingReport] = []
        for st_id, rep in list(self._recent_bearings.items()):
            if abs((rep.timestamp - effective_ts).total_seconds()) > self.config.window_sec:
                continue
            if abs(rep.freq_mhz - report.freq_mhz) <= self.config.freq_tolerance_mhz:
                candidates.append(rep)

        if len(candidates) < self.config.min_stations:
            return None

        fix = triangulate_bearings(candidates, self.config)
        if fix is None:
            return None

        return self._associate_or_create_track(fix)

    def _associate_or_create_track(self, fix: TargetFix) -> TargetTrack:
        """Associate fix with an existing track (by frequency + proximity) or create new."""
        best_track: Optional[TargetTrack] = None
        best_dist_m = float("inf")
        cluster_radius_m = self.config.cluster_radius_km * 1000.0

        for track in self.tracks.values():
            if abs(track.freq_mhz - fix.freq_mhz) > self.config.freq_tolerance_mhz * 2.0:
                continue
            dist_m = haversine_m(track.lat, track.lon, fix.lat, fix.lon)
            if dist_m <= cluster_radius_m and dist_m < best_dist_m:
                best_dist_m = dist_m
                best_track = track

        if best_track is None:
            self._track_seq += 1
            track_id = f"RF-{self._track_seq:03d}"
            band_tag = fix.band.value
            callsign = f"{band_tag}-{fix.freq_mhz:.3f}MHz-{self._track_seq:02d}"
            state = (
                TrackState.CONFIRMED
                if self.config.confirm_hits <= 1
                else TrackState.TENTATIVE
            )
            if self.config.use_kalman_filter:
                self._kalman_filters[track_id] = TargetKalmanFilter(
                    init_lat=fix.lat,
                    init_lon=fix.lon,
                    init_ellipse=fix.ellipse,
                    timestamp=fix.timestamp,
                    process_accel_mps2=self.config.kalman_process_accel,
                )
            track = TargetTrack(
                track_id=track_id,
                callsign=callsign,
                freq_mhz=fix.freq_mhz,
                band=fix.band,
                state=state,
                lat=fix.lat,
                lon=fix.lon,
                mgrs=wgs84_to_mgrs(fix.lat, fix.lon),
                alt_m=fix.alt_m,
                speed_mps=0.0,
                course_deg=0.0,
                ellipse=fix.ellipse,
                gdop=fix.gdop,
                rms_residual_deg=fix.rms_residual_deg,
                avg_confidence=fix.avg_confidence,
                max_power_db=fix.max_power_db,
                num_stations=fix.num_stations,
                hit_count=1,
                first_seen=fix.timestamp,
                last_seen=fix.timestamp,
                bearings=fix.bearings,
                history=[(fix.lat, fix.lon)],
            )
            self.tracks[track_id] = track
            return track

        # Update position & velocity via 2D Constant-Velocity Kalman Filter (or EMA fallback)
        speed_mps = best_track.speed_mps
        course_deg = best_track.course_deg
        if self.config.use_kalman_filter:
            kf = self._kalman_filters.get(best_track.track_id)
            if kf is None:
                kf = TargetKalmanFilter(
                    init_lat=best_track.lat,
                    init_lon=best_track.lon,
                    init_ellipse=best_track.ellipse,
                    timestamp=best_track.last_seen,
                    process_accel_mps2=self.config.kalman_process_accel,
                )
                self._kalman_filters[best_track.track_id] = kf
            new_lat, new_lon, speed_mps, course_deg = kf.update(
                fix.lat, fix.lon, fix.ellipse, fix.timestamp
            )
        else:
            alpha = self.config.smoothing_alpha
            new_lat = round((1.0 - alpha) * best_track.lat + alpha * fix.lat, 6)
            new_lon = round((1.0 - alpha) * best_track.lon + alpha * fix.lon, 6)

        hit_count = best_track.hit_count + 1
        state = (
            TrackState.CONFIRMED
            if hit_count >= self.config.confirm_hits
            else TrackState.TENTATIVE
        )

        history = list(best_track.history)
        if not history or haversine_m(history[-1][0], history[-1][1], new_lat, new_lon) >= 15.0:
            history.append((new_lat, new_lon))
            if len(history) > 120:
                history = history[-120:]

        updated = best_track.model_copy(
            update={
                "freq_mhz": fix.freq_mhz,
                "band": fix.band,
                "state": state,
                "lat": new_lat,
                "lon": new_lon,
                "mgrs": wgs84_to_mgrs(new_lat, new_lon),
                "speed_mps": speed_mps,
                "course_deg": course_deg,
                "ellipse": fix.ellipse,
                "gdop": fix.gdop,
                "rms_residual_deg": fix.rms_residual_deg,
                "avg_confidence": fix.avg_confidence,
                "max_power_db": fix.max_power_db,
                "num_stations": fix.num_stations,
                "hit_count": hit_count,
                "last_seen": fix.timestamp,
                "bearings": fix.bearings,
                "history": history,
            }
        )
        self.tracks[best_track.track_id] = updated
        return updated

    def prune_stale(self, now: Optional[datetime] = None) -> None:
        """Update station online states and transition/drop stale tracks."""
        ref_now = _ensure_utc(now or datetime.now(timezone.utc))

        # Mark stations offline if no heartbeat/bearing for 15 seconds
        for st_id, st in list(self.stations.items()):
            age = (ref_now - _ensure_utc(st.last_seen)).total_seconds()
            if age > 15.0 and not st.ws_connected:
                st.online = False

        # Prune expired tracks
        for tid, track in list(self.tracks.items()):
            age = (ref_now - _ensure_utc(track.last_seen)).total_seconds()
            if age >= self.config.track_drop_sec:
                del self.tracks[tid]
                self._kalman_filters.pop(tid, None)
            elif age >= self.config.track_stale_sec:
                self.tracks[tid] = track.model_copy(update={"state": TrackState.STALE})

    def clear_tracks(self) -> None:
        self.tracks.clear()
        self._kalman_filters.clear()
        self._recent_bearings.clear()

    def get_active_bearings(self, freq_mhz: Optional[float] = None) -> list[BearingReport]:
        """Return recent station bearings (optionally filtered near freq_mhz) for Heatmap / Calibration."""
        now = datetime.now(timezone.utc)
        out: list[BearingReport] = []
        for rep in self._recent_bearings.values():
            if abs((now - _ensure_utc(rep.timestamp)).total_seconds()) > max(self.config.window_sec * 3.0, 15.0):
                continue
            if freq_mhz is not None and abs(rep.freq_mhz - freq_mhz) > self.config.freq_tolerance_mhz:
                continue
            out.append(rep)
        return out

    def get_active_tracks(self, confirmed_only: bool = False) -> list[TargetTrack]:
        if confirmed_only:
            return [t for t in self.tracks.values() if t.state == TrackState.CONFIRMED]
        return list(self.tracks.values())
