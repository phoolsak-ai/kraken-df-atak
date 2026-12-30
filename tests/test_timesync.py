"""Tests for GPS/Chrony time-sync parsing, NTP 4-timestamp math, WS sync, and auto clock-drift compensation."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient
import pytest

from kraken_df.edge.timesync import (
    classify_time_sync,
    compute_ntp_offset_rtt_ms,
    parse_chrony_sources,
    parse_chrony_tracking,
)
from kraken_df.fusion.geo import haversine_m, initial_bearing_deg
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.models import (
    AtakTransportConfig,
    BearingReport,
    FusionConfig,
    ServerAppConfig,
    StationMode,
    TimeSyncQuality,
)
from kraken_df.server.app import create_app


def test_ntp_4_timestamp_offset_and_rtt() -> None:
    # Station is +5000 ms ahead of server, symmetric 40 ms network latency (20 ms each way)
    t1 = 1005000.0
    t2 = 1000020.0
    t3 = 1000025.0
    t4 = 1005045.0
    offset_ms, rtt_ms = compute_ntp_offset_rtt_ms(t1, t2, t3, t4)
    assert offset_ms == pytest.approx(5000.0, abs=0.1)
    assert rtt_ms == pytest.approx(40.0, abs=0.1)

    # Station is -1800000 ms (30 min) behind server
    off2, rtt2 = compute_ntp_offset_rtt_ms(1000.0, 1801015.0, 1801017.0, 1032.0)
    assert off2 == pytest.approx(-1800000.0, abs=0.1)
    assert rtt2 == pytest.approx(30.0, abs=0.1)


def test_parse_chrony_sources_and_tracking() -> None:
    gps_pps_csv = (
        "#,-,GPS,0,4,377,12,-0.002,-0.002,0.100\n"
        "#,*,PPS,0,4,377,8,0.000001,0.000001,0.000010\n"
        "^,+,100.64.0.1,2,6,377,22,0.004,0.004,0.015\n"
    )
    assert parse_chrony_sources(gps_pps_csv) == "GPS+PPS"

    usb_gps_csv = (
        "#,*,GPS,0,4,377,12,-0.015,-0.015,0.100\n"
        "^,+,100.64.0.1,2,6,377,22,0.004,0.004,0.015\n"
    )
    assert parse_chrony_sources(usb_gps_csv) == "GPS"

    ntp_only_csv = (
        "#,?,GPS,0,4,0,10y,0,0,0\n"
        "^,*,100.64.0.1,2,6,377,22,0.004,0.004,0.015\n"
    )
    assert parse_chrony_sources(ntp_only_csv) == "NTP"
    assert parse_chrony_sources("#,?,GPS,0,4,0,10y,0,0,0\n") == "LOCAL"

    tracking_csv = "50505300,PPS,1,1735550000.123,-0.000012,0.000004,0.000001,1.2,0.1,0.2,0.0001,0,Normal\n"
    off_ms, stratum = parse_chrony_tracking(tracking_csv)
    assert stratum == 1
    assert off_ms == pytest.approx(-0.012, abs=0.002)

    assert classify_time_sync(12.0) == TimeSyncQuality.LOCKED
    assert classify_time_sync(450.0) == TimeSyncQuality.DEGRADED
    assert classify_time_sync(-5000.0) == TimeSyncQuality.DRIFTED


def test_auto_clock_drift_compensation_rescues_unsynced_pi() -> None:
    """Station 3 boots offline 30 minutes behind UTC; auto-compensation still yields a 3-station fix."""
    stations = [
        ("kraken-1", "DF-ALPHA", 13.8150, 100.4600, 0.0),
        ("kraken-2", "DF-BRAVO", 13.8050, 100.5850, 0.0),
        ("kraken-3", "DF-CHARLIE", 13.6950, 100.5150, -1800.0),  # 30 minutes behind!
    ]
    true_lat, true_lon = 13.7580, 100.5180
    srv_now = datetime.now(timezone.utc)

    def make_batch() -> list[BearingReport]:
        out = []
        for st_id, cs, lat, lon, drift_sec in stations:
            az = initial_bearing_deg(lat, lon, true_lat, true_lon)
            out.append(
                BearingReport(
                    station_id=st_id,
                    callsign=cs,
                    timestamp=srv_now + timedelta(seconds=drift_sec),
                    mode=StationMode.FIXED,
                    lat=lat,
                    lon=lon,
                    freq_mhz=152.000,
                    doa_relative_deg=az,
                    true_bearing_deg=az,
                    confidence=9.5,
                    power_db=-38.0,
                )
            )
        return out

    # 1. With auto_compensate_clock_drift=False -> Station 3 is dropped from 3s window (only 2 stations fuse)
    no_comp = FusionTracker(FusionConfig(window_sec=3.0, confirm_hits=1, auto_compensate_clock_drift=False))
    trk_no_comp = None
    for rep in make_batch():
        t = no_comp.ingest_bearing(rep, server_now=srv_now)
        if t is not None:
            trk_no_comp = t
    assert trk_no_comp is not None
    assert trk_no_comp.num_stations == 2

    # 2. With auto_compensate_clock_drift=True -> Station 3's -30 min drift is compensated -> 3-station fix!
    with_comp = FusionTracker(FusionConfig(window_sec=3.0, confirm_hits=1, auto_compensate_clock_drift=True))
    trk_comp = None
    for rep in make_batch():
        trk_comp = with_comp.ingest_bearing(rep, server_now=srv_now)
    assert trk_comp is not None
    assert trk_comp.num_stations == 3
    assert haversine_m(true_lat, true_lon, trk_comp.lat, trk_comp.lon) < 15.0

    st3 = with_comp.stations["kraken-3"]
    assert st3.clock_compensated is True
    assert st3.time_sync_quality == TimeSyncQuality.DRIFTED
    assert st3.clock_offset_ms == pytest.approx(-1800000.0, abs=100.0)


def test_ws_station_time_sync_handshake() -> None:
    cfg = ServerAppConfig(
        db_path=":memory:",
        atak=AtakTransportConfig(enabled=False),
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        with client.websocket_connect("/ws/station/kraken-1") as ws:
            ws.send_json(
                {
                    "type": "hello",
                    "callsign": "DF-ALPHA",
                    "mode": "fixed",
                    "lat": 13.815,
                    "lon": 100.46,
                    "gps_fix": True,
                    "time_source": "GPS+PPS",
                }
            )
            ws.send_json({"type": "time_sync_req", "t1_ms": 1735550000000.0})
            res = ws.receive_json()
            assert res["type"] == "time_sync_res"
            assert res["t1_ms"] == 1735550000000.0
            assert "t2_ms" in res and "t3_ms" in res

            ws.send_json(
                {
                    "type": "time_sync_report",
                    "clock_offset_ms": 14.5,
                    "rtt_ms": 22.0,
                    "time_source": "GPS+PPS",
                    "gps_fix": True,
                }
            )

        state = client.get("/api/v1/state").json()
        st = next(s for s in state["stations"] if s["station_id"] == "kraken-1")
        assert st["time_source"] == "GPS+PPS"
        assert st["gps_fix"] is True
        assert st["clock_offset_ms"] == pytest.approx(14.5)
        assert st["rtt_ms"] == pytest.approx(22.0)
        assert st["time_sync_quality"] == "locked"
        assert st["clock_compensated"] is False
