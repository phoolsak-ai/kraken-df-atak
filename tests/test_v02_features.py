"""Comprehensive tests for v0.2.0 Tactical Field Suite features:
1. 2D Constant-Velocity Kalman Filter & ATAK <track> velocity XML
2. 1-Click Field Calibration Wizard (API preview, WS push, station.yaml persistence)
3. 2D Likelihood Heatmap Overlay (math & REST endpoint)
4. Watchlist Frequencies + Geofence Polygons + CoT Hostile escalation + cooldown
5. Mission Recorder, Replay payload, and KML/KMZ export
6. MGRS coordinate conversion, Pi System Health monitor, and Offline MBTiles / Grid server
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
import json
from pathlib import Path
import sqlite3
import time
import xml.etree.ElementTree as ET
import zipfile

from fastapi.testclient import TestClient
import yaml

from kraken_df.atak.cot import build_target_cot
from kraken_df.edge.agent import KrakenEdgeAgent
from kraken_df.edge.syshealth import probe_system_health
from kraken_df.fusion.geo import enu_to_wgs84, haversine_m, initial_bearing_deg
from kraken_df.fusion.heatmap import compute_likelihood_heatmap
from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.models import (
    AtakTransportConfig,
    BearingReport,
    FusionConfig,
    ServerAppConfig,
    StationCalibrateCommand,
    TrackState,
)
from kraken_df.server.alerts import point_in_polygon
from kraken_df.server.app import create_app


# 1x1 valid PNG bytes for MBTiles fixture
TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


def _three_stations() -> list[tuple[str, float, float]]:
    return [
        ("kraken-1", 13.8400, 100.5018),
        ("kraken-2", 13.7140, 100.5780),
        ("kraken-3", 13.7140, 100.4256),
    ]


def _make_server_config(tmp_path: Path) -> ServerAppConfig:
    return ServerAppConfig(
        db_path=str(tmp_path / "test.db"),
        area_state_path=str(tmp_path / "area.json"),
        missions_dir=str(tmp_path / "missions"),
        tile_cache_dir=str(tmp_path / "tiles"),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=False,
        ),
        fusion=FusionConfig(confirm_hits=2, use_kalman_filter=True),
    )


def test_mgrs_conversion_thailand_landmarks() -> None:
    bkk = wgs84_to_mgrs(13.7563, 100.5018)
    assert bkk.startswith("47P PR"), f"Unexpected Bangkok MGRS: {bkk}"
    assert len(bkk.split()) == 4

    cnx = wgs84_to_mgrs(18.7883, 98.9853)
    assert cnx.startswith("47Q"), f"Unexpected Chiang Mai MGRS: {cnx}"

    kkc = wgs84_to_mgrs(16.4419, 102.8360)
    assert kkc.startswith("48Q"), f"Unexpected Khon Kaen MGRS: {kkc}"

    hdy = wgs84_to_mgrs(7.0086, 100.4747)
    assert hdy.startswith("47N"), f"Unexpected Hat Yai MGRS: {hdy}"


def test_kalman_filter_velocity_course_and_atak_track_xml() -> None:
    tracker = FusionTracker(FusionConfig(confirm_hits=2, use_kalman_filter=True))
    stations = _three_stations()
    origin_lat, origin_lon = 13.7563, 100.5018
    t0 = datetime(2026, 12, 30, 12, 0, 0, tzinfo=timezone.utc)

    # Target moves East at 20 m/s over 18 steps (dt = 2.0 s => 40m East per step, 720m total)
    last_track = None
    for step in range(18):
        dt_sec = step * 2.0
        ts = t0 + timedelta(seconds=dt_sec)
        t_lat, t_lon = enu_to_wgs84(20.0 * dt_sec, 0.0, origin_lat, origin_lon)
        for st_id, slat, slon in stations:
            brg = initial_bearing_deg(slat, slon, t_lat, t_lon)
            rep = BearingReport(
                station_id=st_id,
                callsign=st_id.upper(),
                timestamp=ts,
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

    assert last_track is not None
    assert last_track.state == TrackState.CONFIRMED
    assert last_track.mgrs is not None and last_track.mgrs.startswith("47P")
    # Velocity should converge toward ~20 m/s East (course ~90 deg)
    assert 10.0 <= last_track.speed_mps <= 28.0, f"Unexpected Kalman speed: {last_track.speed_mps}"
    assert 75.0 <= last_track.course_deg <= 105.0, f"Unexpected Kalman course: {last_track.course_deg}"

    # Verify ATAK CoT XML includes <track course="..." speed="..."/> and MGRS in remarks
    xml_str = build_target_cot(last_track, AtakTransportConfig())
    root = ET.fromstring(xml_str)
    track_el = root.find("./detail/track")
    assert track_el is not None, "Expected <track> element in CoT XML for moving target"
    assert float(track_el.attrib["speed"]) >= 10.0
    assert 75.0 <= float(track_el.attrib["course"]) <= 105.0
    remarks = root.find("./detail/remarks")
    assert remarks is not None and "MGRS:" in (remarks.text or "")
    assert "Velocity:" in (remarks.text or "")


def test_likelihood_heatmap_math_and_api(tmp_path: Path) -> None:
    target_lat, target_lon = 13.7600, 100.5100
    stations = _three_stations()
    reports = []
    for st_id, slat, slon in stations:
        brg = initial_bearing_deg(slat, slon, target_lat, target_lon)
        reports.append(
            BearingReport(
                station_id=st_id,
                callsign=st_id.upper(),
                lat=slat,
                lon=slon,
                freq_mhz=433.92,
                doa_relative_deg=brg,
                true_bearing_deg=brg,
                confidence=7.5,
                power_db=-52.0,
            )
        )

    hm = compute_likelihood_heatmap(reports, grid_size=28)
    assert hm["num_stations"] == 3
    assert len(hm["points"]) > 10
    assert hm["peak"] is not None
    err_m = haversine_m(target_lat, target_lon, hm["peak"]["lat"], hm["peak"]["lon"])
    assert err_m < 1200.0, f"Heatmap peak too far from true target: {err_m:.1f} m"
    for _, _, intensity in hm["points"]:
        assert 0.0 < intensity <= 1.0

    # Also test REST endpoint via TestClient
    app = create_app(_make_server_config(tmp_path))
    with TestClient(app) as client:
        for rep in reports:
            r = client.post("/api/v1/bearings", json=rep.model_dump(mode="json"))
            assert r.status_code == 200
        res = client.get("/api/v1/heatmap?grid_size=24")
        assert res.status_code == 200
        data = res.json()
        assert data["num_stations"] == 3
        assert len(data["points"]) > 5


def test_field_calibration_wizard_api_ws_and_yaml_persistence(tmp_path: Path) -> None:
    # Part A: Test Edge Agent apply_calibration() persisting to station.yaml
    cfg_file = tmp_path / "station.yaml"
    cfg_data = {
        "station_id": "kraken-1",
        "callsign": "DF-1",
        "server_ws_url": "ws://127.0.0.1:8080/ws/station/kraken-1",
        "cal_offset_deg": 2.5,
    }
    cfg_file.write_text(yaml.safe_dump(cfg_data, sort_keys=False), encoding="utf-8")
    agent = KrakenEdgeAgent(cfg_data, config_path=str(cfg_file))
    ack = agent.apply_calibration(StationCalibrateCommand(cal_offset_deg=-14.25, persist=True))
    assert ack["ok"] is True
    assert ack["persisted"] is True
    assert agent.cal_offset_deg == -14.25
    saved = yaml.safe_load(cfg_file.read_text(encoding="utf-8"))
    assert saved["cal_offset_deg"] == -14.25

    # Part B: Test Server /api/v1/calibrate preview + apply pushing WS command
    app = create_app(_make_server_config(tmp_path))
    ref_lat, ref_lon = 13.7563, 100.5018
    st_lat, st_lon = 13.8400, 100.5018
    expected_brg = initial_bearing_deg(st_lat, st_lon, ref_lat, ref_lon)
    # Station currently reports bearing biased by +12 degrees
    measured_brg = (expected_brg + 12.0) % 360.0

    with TestClient(app) as client:
        with client.websocket_connect("/ws/station/kraken-1") as ws:
            ws.send_text(
                json.dumps(
                    {
                        "type": "hello",
                        "station_id": "kraken-1",
                        "callsign": "DF-1",
                        "lat": st_lat,
                        "lon": st_lon,
                        "cal_offset_deg": 0.0,
                        "cpu_temp_c": 54.2,
                        "cpu_load_pct": 38.0,
                        "mem_used_pct": 44.5,
                    }
                )
            )
            # Ingest a bearing with +12 deg error
            ws.send_text(
                json.dumps(
                    {
                        "type": "bearing",
                        "data": BearingReport(
                            station_id="kraken-1",
                            callsign="DF-1",
                            lat=st_lat,
                            lon=st_lon,
                            freq_mhz=145.0,
                            doa_relative_deg=measured_brg,
                            true_bearing_deg=measured_brg,
                            confidence=8.0,
                            power_db=-50.0,
                            cpu_temp_c=54.2,
                        ).model_dump(mode="json"),
                    }
                )
            )
            # Preview calibration first
            prev = client.post(
                "/api/v1/calibrate",
                json={"ref_lat": ref_lat, "ref_lon": ref_lon, "apply": False, "persist": True},
            )
            assert prev.status_code == 200
            pdata = prev.json()
            assert pdata["applied"] is False
            assert pdata["ref_mgrs"].startswith("47P")
            st_res = pdata["stations"][0]
            assert st_res["status"] == "preview"
            assert abs(st_res["delta_deg"] - (-12.0)) < 0.5
            assert abs(st_res["new_cal_offset_deg"] - (-12.0)) < 0.5

            # Apply calibration and verify Edge WS receives calibrate command
            applied = client.post(
                "/api/v1/calibrate",
                json={"ref_lat": ref_lat, "ref_lon": ref_lon, "apply": True, "persist": True},
            )
            assert applied.status_code == 200
            adata = applied.json()
            assert adata["applied"] is True
            assert adata["stations"][0]["pushed_to_edge_ws"] is True

            ws_cmd = json.loads(ws.receive_text())
            assert ws_cmd["command"] == "calibrate"
            assert abs(ws_cmd["cal_offset_deg"] - (-12.0)) < 0.5
            assert ws_cmd["persist"] is True


def test_watchlist_geofence_alerts_and_cot_hostile_escalation(tmp_path: Path) -> None:
    poly = [
        [13.78, 100.48],
        [13.78, 100.53],
        [13.73, 100.53],
        [13.73, 100.48],
    ]
    assert point_in_polygon(13.7563, 100.5018, poly) is True
    assert point_in_polygon(13.8500, 100.5018, poly) is False

    app = create_app(_make_server_config(tmp_path))
    target_lat, target_lon = 13.7563, 100.5018
    stations = _three_stations()

    with TestClient(app) as client:
        # Add watchlist frequency + geofence polygon
        r_wl = client.post(
            "/api/v1/alerts/watchlist",
            json={
                "label": "Hostile Net 168.275",
                "freq_mhz": 168.275,
                "tolerance_mhz": 0.05,
                "cot_type": "a-h-G-E-S",
                "priority": "high",
            },
        )
        assert r_wl.status_code == 200

        r_gf = client.post(
            "/api/v1/alerts/geofences",
            json={
                "name": "Restricted Zone Alpha",
                "polygon": poly,
                "cot_type": "a-h-G-E-S",
            },
        )
        assert r_gf.status_code == 200

        # Ingest 3 rounds of bearings to confirm track (confirm_hits=2) and trigger alerts + cooldown
        t0 = datetime.now(timezone.utc)
        for round_idx in range(3):
            ts = t0 + timedelta(seconds=round_idx * 1.0)
            for st_id, slat, slon in stations:
                brg = initial_bearing_deg(slat, slon, target_lat, target_lon)
                rep = BearingReport(
                    station_id=st_id,
                    callsign=st_id.upper(),
                    timestamp=ts,
                    lat=slat,
                    lon=slon,
                    freq_mhz=168.275,
                    doa_relative_deg=brg,
                    true_bearing_deg=brg,
                    confidence=8.2,
                    power_db=-49.0,
                )
                resp = client.post("/api/v1/bearings", json=rep.model_dump(mode="json"))
                assert resp.status_code == 200

        state = client.get("/api/v1/state").json()
        assert len(state["tracks"]) == 1
        tr = state["tracks"][0]
        assert tr["state"] == "confirmed"
        assert tr["cot_type_override"] == "a-h-G-E-S"
        assert any("WATCHLIST:" in tag for tag in tr["alert_tags"])
        assert any("GEOFENCE:" in tag for tag in tr["alert_tags"])

        # Cooldown should suppress duplicate alerts across round 2 & 3 => exactly 2 events (1 WL + 1 GF)
        alerts_state = client.get("/api/v1/alerts").json()
        assert len(alerts_state["recent_events"]) == 2
        kinds = {e["rule_type"] for e in alerts_state["recent_events"]}
        assert kinds == {"watchlist", "geofence"}

        # Verify generated ATAK CoT XML uses escalated Hostile type="a-h-G-E-S"
        track_obj = next(iter(app.state.hub.tracker.tracks.values()))
        cot_xml = build_target_cot(track_obj, AtakTransportConfig())
        root = ET.fromstring(cot_xml)
        assert root.attrib["type"] == "a-h-G-E-S"
        remarks = root.find("./detail/remarks")
        assert remarks is not None and "ALERTS:" in (remarks.text or "")


def test_mission_recorder_replay_and_kml_kmz_export(tmp_path: Path) -> None:
    app = create_app(_make_server_config(tmp_path))
    with TestClient(app) as client:
        # Start mission recording
        r_start = client.post("/api/v1/missions/start", json={"name": "Op Test Alpha"})
        assert r_start.status_code == 200
        assert r_start.json()["recording"] is True

        # Step simulator with >0.45s gap so multiple frames are captured past the throttle
        for idx in range(3):
            if idx > 0:
                time.sleep(0.5)
            r_step = client.post("/api/v1/simulator/step")
            assert r_step.status_code == 200

        # Stop recording
        r_stop = client.post("/api/v1/missions/stop")
        assert r_stop.status_code == 200
        saved = r_stop.json()["saved"]
        assert saved is not None
        mission_id = saved["mission_id"]
        assert saved["frame_count"] >= 2

        # Fetch full mission for replay
        r_get = client.get(f"/api/v1/missions/{mission_id}")
        assert r_get.status_code == 200
        mdata = r_get.json()
        assert mdata["name"] == "Op Test Alpha"
        assert len(mdata["frames"]) >= 2

        # Export KML & validate XML structure
        r_kml = client.get(f"/api/v1/missions/{mission_id}/export.kml")
        assert r_kml.status_code == 200
        kml_root = ET.fromstring(r_kml.text)
        assert kml_root.tag.endswith("kml")
        assert "Op Test Alpha" in r_kml.text
        assert "DF Stations" in r_kml.text

        # Export KMZ & validate zip archive contains doc.kml
        r_kmz = client.get(f"/api/v1/missions/{mission_id}/export.kmz")
        assert r_kmz.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_kmz.content), "r") as zf:
            assert "doc.kml" in zf.namelist()
            doc_text = zf.read("doc.kml").decode("utf-8")
            assert "<kml" in doc_text

        # Live export endpoints
        r_live_kmz = client.get("/api/v1/export.kmz")
        assert r_live_kmz.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_live_kmz.content), "r") as zf:
            assert "doc.kml" in zf.namelist()


def test_syshealth_and_offline_mbtiles_server(tmp_path: Path) -> None:
    # Part A: System health probe on Linux
    health = probe_system_health()
    assert health.mem_used_pct is None or (0.0 <= health.mem_used_pct <= 100.0)
    assert health.uptime_sec is None or health.uptime_sec > 0.0

    # Part B: Build a minimal valid MBTiles SQLite archive with TMS Y-flip
    z, x, xyz_y = 12, 3192, 1890
    tms_y = (1 << z) - 1 - xyz_y
    mb_path = tmp_path / "bangkok_test.mbtiles"
    conn = sqlite3.connect(str(mb_path))
    conn.execute("CREATE TABLE metadata (name TEXT, value TEXT)")
    conn.execute("INSERT INTO metadata VALUES ('name', 'Bangkok Tactical Offline')")
    conn.execute("INSERT INTO metadata VALUES ('format', 'png')")
    conn.execute(
        "CREATE TABLE tiles (zoom_level INTEGER, tile_column INTEGER, tile_row INTEGER, tile_data BLOB)"
    )
    conn.execute(
        "INSERT INTO tiles VALUES (?, ?, ?, ?)",
        (z, x, tms_y, TINY_PNG),
    )
    conn.commit()
    conn.close()

    app = create_app(_make_server_config(tmp_path))
    with TestClient(app) as client:
        # Disable online fetch to force 100% offline test
        r_mode = client.post("/api/v1/tiles/mode", data={"allow_online_fetch": "false"})
        assert r_mode.status_code == 200
        assert r_mode.json()["allow_online_fetch"] is False

        # Upload MBTiles file
        with mb_path.open("rb") as fh:
            r_up = client.post(
                "/api/v1/tiles/mbtiles",
                files={"file": ("bangkok_test.mbtiles", fh, "application/octet-stream")},
            )
        assert r_up.status_code == 200
        assert r_up.json()["mbtiles_loaded"] is True
        assert r_up.json()["mbtiles_name"] == "Bangkok Tactical Offline"

        # Request the tile present in MBTiles -> exact PNG bytes + X-Tile-Source: mbtiles
        r_hit = client.get(f"/tiles/{z}/{x}/{xyz_y}.png")
        assert r_hit.status_code == 200
        assert r_hit.headers["x-tile-source"] == "mbtiles"
        assert r_hit.content == TINY_PNG

        # Request a missing tile while offline -> clean tactical SVG grid fallback
        r_miss = client.get("/tiles/12/100/100.png")
        assert r_miss.status_code == 200
        assert r_miss.headers["x-tile-source"] == "offline-grid"
        assert b"OFFLINE GRID" in r_miss.content
