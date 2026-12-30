"""Multi-station bearing buffer, real-time fusion, and emitter track manager."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Optional

from kraken_df.fusion.geo import haversine_m
from kraken_df.fusion.triangulator import triangulate_bearings
from kraken_df.models import (
    BearingReport,
    FusionConfig,
    StationStatus,
    TargetFix,
    TargetTrack,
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
        # Latest bearing report per (station_id, rounded_freq_bucket)
        self._recent_bearings: dict[str, BearingReport] = {}
        self.tracks: dict[str, TargetTrack] = {}
        self._track_seq: int = 0

    def update_config(self, config: FusionConfig) -> None:
        self.config = config

    def register_station(self, status: StationStatus) -> None:
        self.stations[status.station_id] = status

    def set_station_ws_connected(self, station_id: str, connected: bool) -> None:
        st = self.stations.get(station_id)
        if st:
            st.ws_connected = connected
            if connected:
                st.online = True

    def ingest_bearing(self, report: BearingReport) -> Optional[TargetTrack]:
        """Store a new station bearing and attempt multi-station triangulation."""
        now = _ensure_utc(report.timestamp)
        report = report.model_copy(update={"timestamp": now})

        # Update station live status
        prev = self.stations.get(report.station_id)
        callsign = report.callsign or (prev.callsign if prev else report.station_id.upper())
        self.stations[report.station_id] = StationStatus(
            station_id=report.station_id,
            callsign=callsign,
            mode=report.mode,
            online=True,
            lat=report.lat,
            lon=report.lon,
            alt_m=report.alt_m,
            heading_deg=report.heading_deg,
            speed_mps=report.speed_mps,
            freq_mhz=report.freq_mhz,
            ant_spacing_m=report.ant_spacing_m or (prev.ant_spacing_m if prev else 0.30),
            last_bearing_deg=report.true_bearing_deg,
            last_confidence=report.confidence,
            last_power_db=report.power_db,
            last_seen=now,
            reports_count=(prev.reports_count + 1) if prev else 1,
            ws_connected=prev.ws_connected if prev else False,
        )

        # Save latest bearing per station
        self._recent_bearings[report.station_id] = report

        # Collect matching recent bearings within time window and frequency tolerance
        cutoff = now - timedelta(seconds=self.config.window_sec)
        candidates: list[BearingReport] = []
        for st_id, rep in list(self._recent_bearings.items()):
            if rep.timestamp < cutoff:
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
            track = TargetTrack(
                track_id=track_id,
                callsign=callsign,
                freq_mhz=fix.freq_mhz,
                band=fix.band,
                state=state,
                lat=fix.lat,
                lon=fix.lon,
                alt_m=fix.alt_m,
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

        # Exponential smoothing weighted slightly by fix quality (inverse CEP)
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
            if len(history) > 100:
                history = history[-100:]

        updated = best_track.model_copy(
            update={
                "freq_mhz": fix.freq_mhz,
                "band": fix.band,
                "state": state,
                "lat": new_lat,
                "lon": new_lon,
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
            elif age >= self.config.track_stale_sec:
                self.tracks[tid] = track.model_copy(update={"state": TrackState.STALE})

    def clear_tracks(self) -> None:
        self.tracks.clear()
        self._recent_bearings.clear()

    def get_active_tracks(self, confirmed_only: bool = False) -> list[TargetTrack]:
        if confirmed_only:
            return [t for t in self.tracks.values() if t.state == TrackState.CONFIRMED]
        return list(self.tracks.values())
