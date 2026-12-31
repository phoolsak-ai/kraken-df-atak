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
