"""Tests for WGS84/ENU math, 2/3-station triangulation, error ellipse, and multipath outlier rejection."""

from __future__ import annotations

from datetime import datetime, timezone

from kraken_df.fusion.geo import (
    destination_point,
    enu_to_wgs84,
    haversine_m,
    initial_bearing_deg,
    wgs84_to_enu,
)
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.fusion.triangulator import triangulate_bearings
from kraken_df.models import BandType, BearingReport, FusionConfig, StationMode, TrackState


STATIONS = [
    ("kraken-1", "DF-ALPHA", 13.8150, 100.4600),
    ("kraken-2", "DF-BRAVO", 13.8050, 100.5850),
    ("kraken-3", "DF-CHARLIE", 13.6950, 100.5150),
]


def _make_reports(
    target_lat: float,
    target_lon: float,
    freq_mhz: float = 145.0,
    offsets_deg: dict[str, float] | None = None,
    confidences: dict[str, float] | None = None,
    stations: list[tuple[str, str, float, float]] | None = None,
) -> list[BearingReport]:
    offsets = offsets_deg or {}
    confs = confidences or {}
    now = datetime.now(timezone.utc)
    reports = []
    for st_id, callsign, lat, lon in (stations or STATIONS):
        az = (initial_bearing_deg(lat, lon, target_lat, target_lon) + offsets.get(st_id, 0.0)) % 360.0
        reports.append(
            BearingReport(
                station_id=st_id,
                callsign=callsign,
                timestamp=now,
                mode=StationMode.FIXED,
                lat=lat,
                lon=lon,
                freq_mhz=freq_mhz,
                doa_relative_deg=az,
                true_bearing_deg=az,
                confidence=confs.get(st_id, 9.5),
                power_db=-42.0,
            )
        )
    return reports


def test_wgs84_enu_roundtrip_accuracy() -> None:
    ref_lat, ref_lon = 13.7563, 100.5018
    pt_lat, pt_lon = 13.8211, 100.5892
    e, n = wgs84_to_enu(pt_lat, pt_lon, ref_lat, ref_lon)
    lat2, lon2 = enu_to_wgs84(e, n, ref_lat, ref_lon)
    assert haversine_m(pt_lat, pt_lon, lat2, lon2) < 0.05

    # Bearing + destination roundtrip
    az = initial_bearing_deg(ref_lat, ref_lon, pt_lat, pt_lon)
    dist = haversine_m(ref_lat, ref_lon, pt_lat, pt_lon)
    d_lat, d_lon = destination_point(ref_lat, ref_lon, az, dist)
    assert haversine_m(pt_lat, pt_lon, d_lat, d_lon) < 50.0


def test_three_station_clean_vhf_triangulation() -> None:
    true_lat, true_lon = 13.7600, 100.5200
    reports = _make_reports(true_lat, true_lon, freq_mhz=145.000)
    fix = triangulate_bearings(reports)
    assert fix is not None
    assert fix.band == BandType.VHF
    assert fix.num_stations == 3
    err_m = haversine_m(true_lat, true_lon, fix.lat, fix.lon)
    assert err_m < 5.0, f"Expected <5m error for exact bearings, got {err_m:.1f}m"
    assert fix.rms_residual_deg < 0.1
    assert fix.ellipse.semi_major_m >= fix.ellipse.semi_minor_m > 0
    assert fix.ellipse.cep_m > 0
    assert 1.0 <= fix.gdop <= 5.0


def test_three_station_multipath_outlier_rejection_uhf() -> None:
    """When 1 of 3 stations has multipath (+42 deg & degraded MUSIC confidence), LOO rejects it."""
    true_lat, true_lon = 13.7520, 100.5100
    reports = _make_reports(
        true_lat,
        true_lon,
        freq_mhz=433.920,
        offsets_deg={"kraken-1": 0.5, "kraken-2": -0.4, "kraken-3": 42.0},
        confidences={"kraken-1": 9.8, "kraken-2": 9.2, "kraken-3": 2.4},
    )
    cfg = FusionConfig(max_residual_deg=15.0)
    fix = triangulate_bearings(reports, config=cfg)
    assert fix is not None
    assert fix.band == BandType.UHF
    assert fix.num_stations == 2
    rejected = [b for b in fix.bearings if b.rejected]
    assert len(rejected) == 1
    assert rejected[0].station_id == "kraken-3"

    err_m = haversine_m(true_lat, true_lon, fix.lat, fix.lon)
    assert err_m < 250.0, f"Expected clean 2-station recovery (<250m), got {err_m:.1f}m"


def test_four_station_equal_confidence_geometric_outlier_rejection() -> None:
    """With 4 stations of equal confidence, pure geometry identifies the corrupted station."""
    stations_4 = STATIONS + [("kraken-4", "DF-DELTA", 13.7450, 100.4300)]
    true_lat, true_lon = 13.7580, 100.5180
    reports = _make_reports(
        true_lat,
        true_lon,
        freq_mhz=462.5625,
        offsets_deg={"kraken-1": 0.2, "kraken-2": -0.3, "kraken-3": 0.4, "kraken-4": 38.0},
        stations=stations_4,
    )
    fix = triangulate_bearings(reports, config=FusionConfig(max_residual_deg=12.0))
    assert fix is not None
    assert fix.num_stations == 3
    rejected = [b for b in fix.bearings if b.rejected]
    assert len(rejected) == 1
    assert rejected[0].station_id == "kraken-4"
    assert haversine_m(true_lat, true_lon, fix.lat, fix.lon) < 100.0


def test_tracker_confirms_track_after_multiple_hits() -> None:
    cfg = FusionConfig(confirm_hits=2, smoothing_alpha=0.5)
    tracker = FusionTracker(cfg)
    true_lat, true_lon = 13.7620, 100.5120

    # Round 1: 3 stations report -> TENTATIVE
    track1 = None
    for rep in _make_reports(true_lat, true_lon, freq_mhz=446.006):
        track1 = tracker.ingest_bearing(rep)
    assert track1 is not None
    assert track1.state == TrackState.CONFIRMED  # 2nd station creates tentative, 3rd confirms!
    assert track1.hit_count >= 2
    assert haversine_m(true_lat, true_lon, track1.lat, track1.lon) < 50.0
