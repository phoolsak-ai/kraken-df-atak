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
    VantageSnapshot,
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
        # Spatially separated vantage snapshots for 1-Kraken Mobile / Multi-Point DF mode
        # Each entry: (synthetic_report, base_station_id, manual_pin)
        self._vantage_snapshots: list[tuple[BearingReport, str, bool]] = []
        self._vantage_seq: int = 0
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

        # In 1-Kraken Mobile / Multi-Point mode, also record spatially separated vantage snapshots
        if self.config.single_station_mode:
            self._record_vantage_snapshot(report, callsign, effective_ts)

        # Collect matching recent bearings within symmetric time window and frequency tolerance
        candidates: list[BearingReport] = []
        for st_id, rep in list(self._recent_bearings.items()):
            if abs((rep.timestamp - effective_ts).total_seconds()) > self.config.window_sec:
                continue
            if abs(rep.freq_mhz - report.freq_mhz) <= self.config.freq_tolerance_mhz:
                candidates.append(rep)

        # Fallback to synthetic baseline snapshots when fewer than min_stations real stations report
        if len(candidates) < self.config.min_stations and self.config.single_station_mode:
            snap_candidates: list[BearingReport] = []
            for snap_rep, _, _ in self._vantage_snapshots:
                if abs((effective_ts - _ensure_utc(snap_rep.timestamp)).total_seconds()) > self.config.single_station_window_sec:
                    continue
                if abs(snap_rep.freq_mhz - report.freq_mhz) <= self.config.freq_tolerance_mhz:
                    snap_candidates.append(snap_rep)
            if len(snap_candidates) >= self.config.min_stations:
                candidates = snap_candidates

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

        # Prune expired 1-Kraken vantage snapshots
        self._prune_vantage_snapshots(ref_now)

    def _prune_vantage_snapshots(self, ref_now: datetime) -> None:
        if not self._vantage_snapshots:
            return
        max_age = self.config.single_station_window_sec
        self._vantage_snapshots = [
            entry
            for entry in self._vantage_snapshots
            if abs((ref_now - _ensure_utc(entry[0].timestamp)).total_seconds()) <= max_age
        ]

    def _record_vantage_snapshot(
        self,
        report: BearingReport,
        callsign: str,
        effective_ts: datetime,
        force_pin: bool = False,
    ) -> Optional[BearingReport]:
        """Capture or refine a spatially separated bearing snapshot for 1-Kraken Mobile DF."""
        self._prune_vantage_snapshots(effective_ts)
        if report.confidence < self.config.min_confidence or report.power_db < self.config.min_power_db:
            return None

        base_id = report.station_id
        min_spacing = 20.0 if force_pin else self.config.single_station_min_spacing_m

        nearest_idx: Optional[int] = None
        nearest_dist = float("inf")
        same_group_indices: list[int] = []

        for idx, (snap_rep, snap_base_id, _) in enumerate(self._vantage_snapshots):
            if snap_base_id != base_id:
                continue
            if abs(snap_rep.freq_mhz - report.freq_mhz) > self.config.freq_tolerance_mhz:
                continue
            same_group_indices.append(idx)
            dist = haversine_m(snap_rep.lat, snap_rep.lon, report.lat, report.lon)
            if dist < nearest_dist:
                nearest_dist = dist
                nearest_idx = idx

        # If still within min_spacing of an existing vantage point:
        # - Only refine in-place when nearly stationary (<= 15 m) so a moving vehicle
        #   does not drag the anchor point forward along the road.
        if nearest_idx is not None and nearest_dist < min_spacing:
            old_rep, old_base, old_pin = self._vantage_snapshots[nearest_idx]
            if force_pin or (nearest_dist <= 15.0 and report.confidence >= (old_rep.confidence - 0.6)):
                updated_rep = report.model_copy(
                    update={
                        "station_id": old_rep.station_id,
                        "callsign": old_rep.callsign,
                        "lat": old_rep.lat,
                        "lon": old_rep.lon,
                        "timestamp": effective_ts,
                    }
                )
                self._vantage_snapshots[nearest_idx] = (
                    updated_rep,
                    old_base,
                    old_pin or force_pin,
                )
                return updated_rep
            return old_rep

        # Otherwise create a new spatially distinct virtual vantage point
        self._vantage_seq += 1
        snap_id = f"{base_id}#P{self._vantage_seq}"
        snap_cs = f"{callsign}·P{self._vantage_seq}"
        snap_rep = report.model_copy(
            update={
                "station_id": snap_id,
                "callsign": snap_cs,
                "timestamp": effective_ts,
            }
        )
        self._vantage_snapshots.append((snap_rep, base_id, force_pin))

        # Enforce max points per (station, freq) — prefer evicting oldest non-pinned point
        same_group_indices = [
            i
            for i, (sr, sb, _) in enumerate(self._vantage_snapshots)
            if sb == base_id and abs(sr.freq_mhz - report.freq_mhz) <= self.config.freq_tolerance_mhz
        ]
        while len(same_group_indices) > self.config.single_station_max_points:
            non_pinned = [i for i in same_group_indices if not self._vantage_snapshots[i][2]]
            evict_idx = non_pinned[0] if non_pinned else same_group_indices[0]
            self._vantage_snapshots.pop(evict_idx)
            same_group_indices = [
                i
                for i, (sr, sb, _) in enumerate(self._vantage_snapshots)
                if sb == base_id and abs(sr.freq_mhz - report.freq_mhz) <= self.config.freq_tolerance_mhz
            ]
        return snap_rep

    def pin_current_vantage(self, station_id: Optional[str] = None) -> list[VantageSnapshot]:
        """Manually pin the latest bearing(s) as vantage snapshots (useful when relocating 1 Kraken on foot/car)."""
        now = datetime.now(timezone.utc)
        for st_id, rep in list(self._recent_bearings.items()):
            if station_id and st_id != station_id:
                continue
            st = self.stations.get(st_id)
            cs = st.callsign if st else (rep.callsign or st_id.upper())
            self._record_vantage_snapshot(rep, cs, now, force_pin=True)
        return self.get_vantage_snapshots()

    def clear_vantage_snapshots(self) -> int:
        count = len(self._vantage_snapshots)
        self._vantage_snapshots.clear()
        return count

    def get_vantage_snapshots(self) -> list[VantageSnapshot]:
        self._prune_vantage_snapshots(datetime.now(timezone.utc))
        return [
            VantageSnapshot(
                snapshot_id=sr.station_id,
                station_id=base_id,
                callsign=sr.callsign or sr.station_id,
                timestamp=sr.timestamp,
                lat=sr.lat,
                lon=sr.lon,
                freq_mhz=sr.freq_mhz,
                true_bearing_deg=sr.true_bearing_deg,
                confidence=sr.confidence,
                power_db=sr.power_db,
                manual_pin=pinned,
            )
            for sr, base_id, pinned in self._vantage_snapshots
        ]

    def clear_tracks(self) -> None:
        self.tracks.clear()
        self._kalman_filters.clear()
        self._recent_bearings.clear()
        self._vantage_snapshots.clear()

    def get_active_bearings(self, freq_mhz: Optional[float] = None) -> list[BearingReport]:
        """Return recent station bearings (or 1-Kraken vantage snapshots) for Heatmap / Calibration."""
        now = datetime.now(timezone.utc)
        out: list[BearingReport] = []
        for rep in self._recent_bearings.values():
            if abs((now - _ensure_utc(rep.timestamp)).total_seconds()) > max(self.config.window_sec * 3.0, 15.0):
                continue
            if freq_mhz is not None and abs(rep.freq_mhz - freq_mhz) > self.config.freq_tolerance_mhz:
                continue
            out.append(rep)

        if len(out) < 2 and self.config.single_station_mode:
            self._prune_vantage_snapshots(now)
            snap_out: list[BearingReport] = []
            for snap_rep, _, _ in self._vantage_snapshots:
                if freq_mhz is not None and abs(snap_rep.freq_mhz - freq_mhz) > self.config.freq_tolerance_mhz:
                    continue
                snap_out.append(snap_rep)
            if len(snap_out) >= 2:
                return snap_out
        return out

    def get_active_tracks(self, confirmed_only: bool = False) -> list[TargetTrack]:
        if confirmed_only:
            return [t for t in self.tracks.values() if t.state == TrackState.CONFIRMED]
        return list(self.tracks.values())
