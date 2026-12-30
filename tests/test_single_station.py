"""Tests for 1-Kraken Mobile / Multi-Point Synthetic Baseline DF Mode."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from fastapi.testclient import TestClient

from kraken_df.fusion.geo import enu_to_wgs84, haversine_m, initial_bearing_deg
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.models import (
    AtakTransportConfig,
    BearingReport,
    FusionConfig,
    ServerAppConfig,
    StationMode,
    TrackState,
)
from kraken_df.server.app import create_app


def _make_config(tmp_path: Path) -> ServerAppConfig:
    return ServerAppConfig(
        db_path=str(tmp_path / "solo.db"),
        area_state_path=str(tmp_path / "area.json"),
        missions_dir=str(tmp_path / "missions"),
        tile_cache_dir=str(tmp_path / "tiles"),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=False,
        ),
        fusion=FusionConfig(
            confirm_hits=2,
            single_station_mode=True,
            single_station_min_spacing_m=80.0,
            single_station_window_sec=180.0,
        ),
    )


def test_single_kraken_mobile_triangulates_along_drive_path() -> None:
    """One KrakenSDR driving along 3 vantage points (>=80m apart) accurately locates an emitter."""
    tracker = FusionTracker(
        FusionConfig(
            confirm_hits=2,
            single_station_mode=True,
            single_station_min_spacing_m=80.0,
            single_station_window_sec=180.0,
        )
    )
    target_lat, target_lon = 13.7600, 100.5100
    t0 = datetime.now(timezone.utc)

    # Single car (station_id="kraken-1") drives past 4 points separated by 400m each
    vantage_offsets_enu = [
        (-800.0, -700.0),   # Point 1
        (-780.0, -695.0),   # Too close (<80m) -> refines Point 1, should NOT create duplicate!
        (0.0, -900.0),      # Point 2 (>80m away) -> 2-point triangulation starts!
        (800.0, -600.0),    # Point 3 -> 3-point triangulation confirms track!
        (900.0, 200.0),     # Point 4 -> 4-point refined fix
    ]

    last_track = None
    for idx, (e_m, n_m) in enumerate(vantage_offsets_enu):
        ts = t0 + timedelta(seconds=idx * 12.0)
        slat, slon = enu_to_wgs84(e_m, n_m, target_lat, target_lon)
        brg = initial_bearing_deg(slat, slon, target_lat, target_lon)
        rep = BearingReport(
            station_id="kraken-1",
            callsign="DF-CAR-1",
            timestamp=ts,
            mode=StationMode.MOBILE,
            lat=slat,
            lon=slon,
            freq_mhz=145.0,
            doa_relative_deg=brg,
            true_bearing_deg=brg,
            confidence=8.5,
            power_db=-48.0,
        )
        tr = tracker.ingest_bearing(rep, server_now=ts)
        if tr is not None:
            last_track = tr

    snaps = tracker.get_vantage_snapshots()
    assert len(snaps) == 4, f"Expected 4 spatially distinct snapshots (merged close duplicate), got {len(snaps)}"
    assert last_track is not None
    assert last_track.state == TrackState.CONFIRMED
    err_m = haversine_m(target_lat, target_lon, last_track.lat, last_track.lon)
    assert err_m < 120.0, f"Single-Kraken triangulated fix too far from target: {err_m:.1f} m"

    # Heatmap bearings fallback should also return the 4 vantage snapshots
    active_for_heatmap = tracker.get_active_bearings(freq_mhz=145.0)
    assert len(active_for_heatmap) == 4


def test_single_station_api_pin_clear_and_solo_drive_sim(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        # Check initial GET /api/v1/single-station
        r0 = client.get("/api/v1/single-station")
        assert r0.status_code == 200
        assert r0.json()["enabled"] is True

        # Update spacing to 60m via PUT
        r_upd = client.put(
            "/api/v1/single-station",
            json={"enabled": True, "min_spacing_m": 60.0, "window_sec": 240.0},
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["min_spacing_m"] == 60.0

        # Start 1-Kraken solo drive simulator (only 1 mobile station emits bearings)
        r_sim = client.post("/api/v1/simulator/start", json={"single_station_drive": True})
        assert r_sim.status_code == 200
        assert r_sim.json()["single_station_drive"] is True
        assert len(r_sim.json()["stations"]) == 1

        # Step simulator 12 times (28 m/s * 1s = 28m/step => ~336m driven -> >= 4 vantage points)
        for _ in range(12):
            rs = client.post("/api/v1/simulator/step")
            assert rs.status_code == 200

        client.post("/api/v1/simulator/stop")

        state = client.get("/api/v1/state").json()
        assert len(state["stations"]) == 1
        assert len(state["vantage_snapshots"]) >= 3
        assert len(state["tracks"]) >= 1

        # Heatmap should work cleanly with 1 KrakenSDR using vantage snapshots
        r_hm = client.get("/api/v1/heatmap?grid_size=20")
        assert r_hm.status_code == 200
        assert r_hm.json()["num_stations"] >= 3

        # Manual pin + clear endpoints
        r_pin = client.post("/api/v1/single-station/pin", json={})
        assert r_pin.status_code == 200
        assert r_pin.json()["count"] >= 3

        r_clr = client.post("/api/v1/single-station/clear")
        assert r_clr.status_code == 200
        assert r_clr.json()["cleared"] >= 3
        assert client.get("/api/v1/single-station").json()["snapshots"] == []
