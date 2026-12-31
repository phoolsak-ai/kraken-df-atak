"""Regression tests for Critical / High security & reliability fixes:
1. AtakPublisher TLS check_hostname fix, write lock/timeout, and background reader drain loop
2. MissionManager Path Traversal protection & in-memory summary cache (zero disk reads per broadcast)
3. Streaming 1 MB chunk uploads for MBTiles / SRTM (no OOM, clean temp cleanup)
4. Optional api_token authentication on /api/v1/* and /ws/* endpoints
5. Web Dashboard XSS escaping helpers (escHtml / escJsArg)
"""

from __future__ import annotations

import asyncio
from pathlib import Path
import ssl

from fastapi.testclient import TestClient
import pytest
from starlette.websockets import WebSocketDisconnect

from kraken_df.atak.publisher import AtakPublisher
from kraken_df.models import AtakTransportConfig, ServerAppConfig
from kraken_df.server.app import create_app
from kraken_df.server.mission import MissionManager


def _make_config(tmp_path: Path, api_token: str | None = None) -> ServerAppConfig:
    return ServerAppConfig(
        api_token=api_token,
        db_path=str(tmp_path / "hardening.db"),
        area_state_path=str(tmp_path / "area.json"),
        plan_state_path=str(tmp_path / "plan.json"),
        missions_dir=str(tmp_path / "missions"),
        tile_cache_dir=str(tmp_path / "tiles"),
        srtm_dir=str(tmp_path / "srtm"),
        elevation_cache_path=str(tmp_path / "elev_cache.json"),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=False,
        ),
    )


@pytest.mark.asyncio
async def test_atak_publisher_tls_context_and_tcp_reader_drain() -> None:
    # 1. Regression: ca_cert=None with verify_hostname=True must NOT raise ValueError
    pub_tls = AtakPublisher(
        AtakTransportConfig(
            tak_server_enabled=True,
            tak_server_use_tls=True,
            tak_server_ca_cert=None,
            tak_server_verify_hostname=True,
        )
    )
    ctx = pub_tls._build_tls_context()
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False
    await pub_tls.close()

    # 2. Regression: TAK Server TCP drain loop reads server-pushed traffic and detects remote close
    received_from_client: list[bytes] = []
    close_trigger = asyncio.Event()

    async def mock_tak_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        line = await reader.readline()
        received_from_client.append(line)
        # Push server traffic back (like TAK Server pings / other users' CoT)
        writer.write(b"<event uid='tak-ping'/>\n" * 20)
        await writer.drain()
        await close_trigger.wait()
        writer.close()
        await writer.wait_closed()

    server = await asyncio.start_server(mock_tak_handler, "127.0.0.1", 0)
    port = server.sockets[0].getsockname()[1]

    pub = AtakPublisher(
        AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=True,
            tak_server_host="127.0.0.1",
            tak_server_port=port,
            tak_server_use_tls=False,
        )
    )
    try:
        ok = await pub.send_raw_cot("<event uid='df-test'/>", label="test")
        assert ok is True
        assert pub.tak_connected is True
        assert pub._tak_drain_task is not None
        await asyncio.sleep(0.05)
        assert any(b"df-test" in msg for msg in received_from_client)

        # Remote TAK Server closes socket -> drain loop detects EOF and flips tak_connected=False
        close_trigger.set()
        await asyncio.sleep(0.08)
        assert pub.tak_connected is False
    finally:
        await pub.close()
        server.close()
        await server.wait_closed()


def test_mission_manager_blocks_path_traversal_and_uses_summary_cache(tmp_path: Path) -> None:
    missions_dir = tmp_path / "missions"
    missions_dir.mkdir(parents=True)
    secret_file = tmp_path / "secret.json"
    secret_file.write_text('{"secret": "do-not-read"}', encoding="utf-8")

    mm = MissionManager(missions_dir=str(missions_dir), persist=True)

    # Path traversal attempts must be rejected cleanly
    assert mm.get_mission("../secret") is None
    assert mm.get_mission("..\\secret") is None
    assert mm.delete_mission("../secret") is False
    assert secret_file.exists()

    # Record a valid mission and verify summary cache serves list_missions without touching disk
    mm.start_recording(name="Cache Test")
    saved = mm.stop_recording()
    assert saved is not None
    mid = saved["mission_id"]
    assert any(m["mission_id"] == mid for m in mm.list_missions())

    # Remove disk file directly; cached list_missions still works without re-reading disk on every tick
    mission_fp = missions_dir / f"{mid}.json"
    assert mission_fp.exists()
    mission_fp.unlink()
    assert any(m["mission_id"] == mid for m in mm.list_missions())


def test_streaming_uploads_and_empty_file_cleanup(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        # Empty MBTiles rejected cleanly with no leftover temp files
        r_empty_mb = client.post(
            "/api/v1/tiles/mbtiles",
            files={"file": ("empty.mbtiles", b"", "application/octet-stream")},
        )
        assert r_empty_mb.status_code == 400
        maps_dir = tmp_path / "maps"
        if maps_dir.exists():
            assert not list(maps_dir.glob("*.tmp"))

        # Multi-chunk (>1.2 MB) SRTM .hgt stream upload succeeds cleanly
        big_hgt = b"\x01\x2c" * (650_000)  # ~1.3 MB (> 1 MB chunk boundary)
        r_srtm = client.post(
            "/api/v1/planner/srtm",
            files={"file": ("N13E100.hgt", big_hgt, "application/octet-stream")},
        )
        assert r_srtm.status_code == 200
        assert "N13E100.hgt" in r_srtm.json()["imported"]
        assert (tmp_path / "srtm" / "N13E100.hgt").stat().st_size == len(big_hgt)


def test_optional_api_token_auth_http_and_websocket(tmp_path: Path) -> None:
    secret = "tactical-secret-2026"
    app = create_app(_make_config(tmp_path, api_token=secret))
    with TestClient(app) as client:
        # Healthcheck stays open for Docker/systemd monitors
        assert client.get("/api/v1/health").status_code == 200

        # Protected endpoints require valid token
        assert client.get("/api/v1/state").status_code == 401
        assert client.get("/api/v1/state", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/api/v1/simulator/start").status_code == 401

        # Valid token works via Bearer header, X-API-Key header, or ?token= query param
        assert client.get("/api/v1/state", headers={"Authorization": f"Bearer {secret}"}).status_code == 200
        assert client.get("/api/v1/state", headers={"X-API-Key": secret}).status_code == 200
        assert client.get(f"/api/v1/state?token={secret}").status_code == 200

        # WebSocket rejects unauthorized clients and accepts valid token
        with pytest.raises(WebSocketDisconnect):
            with client.websocket_connect("/ws/dashboard") as ws:
                ws.receive_text()

        with client.websocket_connect(f"/ws/dashboard?token={secret}") as ws:
            snap = ws.receive_json()
            assert "stations" in snap


def test_web_dashboard_contains_xss_escaping_helpers() -> None:
    html_path = Path(__file__).resolve().parent.parent / "kraken_df" / "web" / "index.html"
    src = html_path.read_text(encoding="utf-8")
    assert "function escHtml(" in src
    assert "function escJsArg(" in src
    assert "${escHtml(t.callsign)}" in src
    assert "${escHtml(m.name)}" in src
    assert "${escHtml(w.label)}" in src


@pytest.mark.asyncio
async def test_telegram_alert_uses_escaped_html_mode() -> None:
    from kraken_df.models import AlertChannelConfig, AlertEvent
    from kraken_df.server.alerts import AlertEngine

    captured: list[dict] = []

    class DummyResp:
        status_code = 200
        text = "ok"

    class DummyHttp:
        async def post(self, url: str, json: dict) -> DummyResp:
            captured.append({"url": url, "json": json})
            return DummyResp()

        async def aclose(self) -> None:
            pass

    eng = AlertEngine(
        config=AlertChannelConfig(
            enabled=True,
            telegram_enabled=True,
            telegram_bot_token="123456:ABCDEF",
            telegram_chat_id="-100999",
        )
    )
    eng._http = DummyHttp()  # type: ignore[assignment]

    ev = AlertEvent(
        alert_id="alt-1",
        rule_type="watchlist",
        rule_id="wl-1",
        rule_name="Zone_1 <Restricted> *Alpha*",
        track_id="RF-001",
        callsign="DF_ALPHA_<1>",
        freq_mhz=168.275,
        lat=13.7563,
        lon=100.5018,
        mgrs="47P PR 62474 21284",
        cep_m=120.0,
        message="test",
    )
    await eng._send_telegram(ev)
    assert len(captured) == 1
    body = captured[0]["json"]
    assert body["parse_mode"] == "HTML"
    assert "&lt;Restricted&gt;" in body["text"]
    assert "Zone_1" in body["text"]
    assert "DF_ALPHA_&lt;1&gt;" in body["text"]


@pytest.mark.asyncio
async def test_edge_malformed_json_and_gpsd_resilience() -> None:
    from kraken_df.edge.gps_heading import PoseProvider
    from kraken_df.edge.kraken_client import parse_doa_payload
    from kraken_df.models import StationMode

    # Half-written / corrupted JSON from krakensdr_doa must return [] cleanly
    assert parse_doa_payload('{"doa_deg": 45.0, "broken') == []
    assert parse_doa_payload("[{bad json") == []

    # Mock gpsd sending a malformed JSON line followed by a valid TPV fix
    async def mock_gpsd(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        await reader.readline()  # ?WATCH=...
        writer.write(b"{corrupted partial line\n")
        writer.write(b'{"class":"TPV","mode":3,"lat":13.7711,"lon":100.5222,"alt":25.0,"speed":5.0,"track":135.0}\n')
        await writer.drain()
        await asyncio.sleep(0.2)
        writer.close()
        await writer.wait_closed()

    srv = await asyncio.start_server(mock_gpsd, "127.0.0.1", 0)
    port = srv.sockets[0].getsockname()[1]
    pose = PoseProvider(mode=StationMode.MOBILE, gps_source="gpsd", gpsd_host="127.0.0.1", gpsd_port=port)
    pose.start()
    try:
        await asyncio.sleep(0.12)
        p = pose.get_pose()
        assert p.has_gps_lock is True
        assert abs(p.lat - 13.7711) < 1e-4
        assert abs(p.lon - 100.5222) < 1e-4
        assert abs(p.heading_deg - 135.0) < 0.1
    finally:
        await pose.stop()
        srv.close()
        await srv.wait_closed()


def test_sqlite_detection_store_wal_mode_and_auto_pruning(tmp_path: Path) -> None:
    from kraken_df.models import BandType, ErrorEllipse, TargetTrack, TrackState
    from kraken_df.server.storage import DetectionStore

    db_file = tmp_path / "wal_test.db"
    store = DetectionStore(db_path=str(db_file), max_rows=100, prune_every=20)
    try:
        mode = store._conn.execute("PRAGMA journal_mode;").fetchone()[0]
        assert str(mode).lower() == "wal"

        # Insert 135 rows -> auto-prune keeps count <= 100
        for i in range(135):
            trk = TargetTrack(
                track_id=f"RF-{i:03d}",
                callsign=f"VHF-{i}",
                freq_mhz=145.0,
                band=BandType.VHF,
                state=TrackState.CONFIRMED,
                lat=13.7563,
                lon=100.5018,
                ellipse=ErrorEllipse(semi_major_m=150.0, semi_minor_m=100.0, angle_deg=0.0, cep_m=125.0),
                gdop=1.5,
                rms_residual_deg=1.0,
                avg_confidence=8.0,
                max_power_db=-50.0,
                num_stations=3,
            )
            store.record_track(trk)

        store.prune_old_rows()
        total = store._conn.execute("SELECT COUNT(*) FROM target_fixes").fetchone()[0]
        assert total == 100
        # Newest row (RF-134) is preserved
        newest = store.recent_fixes(limit=1)[0]
        assert newest["track_id"] == "RF-134"
    finally:
        store.close()


def test_ws_station_reconnect_does_not_evict_new_socket(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    with TestClient(app) as client:
        # First connection opens, then a newer connection for the SAME station_id connects before old closes
        ws_old = client.websocket_connect("/ws/station/kraken-1")
        ws_old.__enter__()
        ws_new = client.websocket_connect("/ws/station/kraken-1")
        ws_new.__enter__()
        try:
            # Close the old stale socket; new socket MUST remain registered!
            ws_old.__exit__(None, None, None)
            assert "kraken-1" in app.state.hub.station_sockets
        finally:
            ws_new.__exit__(None, None, None)
        assert "kraken-1" not in app.state.hub.station_sockets


def test_low_severity_mgrs_boundary_pi_username_and_geodesic_sampling() -> None:
    import io
    import zipfile
    import yaml

    from kraken_df.fusion.mgrs import wgs84_to_mgrs
    from kraken_df.fusion.planner import build_deployment_station_bundle_zip
    from kraken_df.fusion.terrain import sample_path_points
    from kraken_df.models import DeploymentPlan, PlannedStation

    # 1. MGRS consistency at 100 km grid boundary vicinity
    m1 = wgs84_to_mgrs(13.7563, 100.5018, precision=5)
    assert len(m1.split()) == 4 and len(m1.split()[2]) == 5 and len(m1.split()[3]) == 5

    # 2. Custom pi_username flows into exported station.yaml and install_commands.sh
    plan = DeploymentPlan(
        plan_name="Custom Pi User Test",
        freq_mhz=145.0,
        server_host="100.64.0.55",
        pi_username="pi",
        stations=[
            PlannedStation(station_id="kraken-1", callsign="DF-1", lat=13.80, lon=100.50),
            PlannedStation(station_id="kraken-2", callsign="DF-2", lat=13.72, lon=100.55),
        ],
    )
    zbytes = build_deployment_station_bundle_zip(plan)
    with zipfile.ZipFile(io.BytesIO(zbytes), "r") as zf:
        s1 = yaml.safe_load(zf.read("kraken-1_station.yaml").decode("utf-8"))
        assert s1["kraken_settings_path"] == "/home/pi/krakensdr_doa/krakensdr_doa/_share/settings.json"
        sh = zf.read("install_commands.sh").decode("utf-8")
        assert "--user pi" in sh

    # 3. Geodesic path sampling endpoints match exactly and distances are strictly monotonic
    pts = sample_path_points(13.7563, 100.5018, 18.7883, 98.9853, num_samples=25)
    assert len(pts) == 25
    assert pts[0][0] == 13.7563 and pts[0][1] == 100.5018 and pts[0][2] == 0.0
    assert pts[-1][0] == 18.7883 and pts[-1][1] == 98.9853
    assert all(pts[i][2] < pts[i + 1][2] for i in range(len(pts) - 1))


