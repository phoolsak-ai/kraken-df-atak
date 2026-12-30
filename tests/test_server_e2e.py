"""End-to-end integration test: 3-station simulator -> FastAPI server -> triangulation -> ATAK UDP CoT."""

from __future__ import annotations

import socket
from xml.etree import ElementTree as ET

from fastapi.testclient import TestClient

from kraken_df.fusion.geo import haversine_m
from kraken_df.models import AtakTransportConfig, FusionConfig, ServerAppConfig
from kraken_df.server.app import create_app


def test_end_to_end_3station_fusion_and_atak_output() -> None:
    # Local UDP listener acting as ATAK device
    rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx_sock.bind(("127.0.0.1", 0))
    rx_sock.settimeout(2.0)
    udp_port = rx_sock.getsockname()[1]

    cfg = ServerAppConfig(
        db_path=":memory:",
        fusion=FusionConfig(confirm_hits=2, smoothing_alpha=0.6),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=True,
            udp_unicast_targets=[f"127.0.0.1:{udp_port}"],
            tak_server_enabled=False,
            min_publish_interval_sec=0.2,
        ),
    )
    app = create_app(config=cfg)

    try:
        with TestClient(app) as client:
            # 1. Verify Web Dashboard serves HTML
            home = client.get("/")
            assert home.status_code == 200
            assert "KRAKEN-DF" in home.text

            # 2. Tune to UHF 433.920 MHz
            tune_resp = client.post("/api/v1/tune", json={"freq_mhz": 433.920})
            assert tune_resp.status_code == 200
            assert tune_resp.json()["freq_mhz"] == 433.92

            # 3. Configure deterministic low-noise UHF emitter and step simulator
            emitter_lat, emitter_lon = 13.7580, 100.5180
            em_resp = client.post(
                "/api/v1/simulator/emitter",
                json={
                    "emitter_id": "TEST-UHF",
                    "freq_mhz": 433.920,
                    "lat": emitter_lat,
                    "lon": emitter_lon,
                    "noise_sigma_deg": 0.4,
                    "moving": False,
                },
            )
            assert em_resp.status_code == 200

            step_resp = client.post("/api/v1/simulator/step")
            assert step_resp.status_code == 200
            data = step_resp.json()
            assert data["generated"] == 3
            assert len(data["tracks"]) == 1

            trk = data["tracks"][0]
            assert trk["band"] == "UHF"
            assert trk["state"] == "confirmed"
            assert trk["num_stations"] == 3
            assert haversine_m(emitter_lat, emitter_lon, trk["lat"], trk["lon"]) < 250.0

            # 4. Verify SQLite history & GeoJSON export
            geo = client.get("/api/v1/export.geojson").json()
            assert geo["type"] == "FeatureCollection"
            assert len(geo["features"]) >= 1

            # 5. Verify actual ATAK CoT XML packets arrived via UDP
            received_uids: set[str] = set()
            rx_sock.settimeout(0.5)
            while True:
                try:
                    pkt, _ = rx_sock.recvfrom(65535)
                    root = ET.fromstring(pkt.decode("utf-8"))
                    received_uids.add(root.attrib["uid"])
                except socket.timeout:
                    break

            assert any(u.startswith("KRAKEN-DF-STATION-") for u in received_uids)
            assert any(u.startswith("KRAKEN-DF-LOB-") for u in received_uids)
            assert any(u.startswith("KRAKEN-DF-TARGET-") for u in received_uids)
            assert any(u.startswith("KRAKEN-DF-ELLIPSE-") for u in received_uids)
    finally:
        rx_sock.close()
