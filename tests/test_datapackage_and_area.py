"""Tests for ATAK Data Package (.zip / .p12) mTLS extraction, startup auto-load, and Area config."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
import io
from pathlib import Path
import zipfile

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.hazmat.primitives.serialization import pkcs12
from cryptography.x509.oid import NameOID
from fastapi.testclient import TestClient
import pytest

from kraken_df.atak.datapackage import extract_atak_data_package, parse_connect_string
from kraken_df.config import (
    DEFAULT_VHF_UHF_PRESETS,
    THAILAND_AREA_PRESETS,
    load_saved_area_config,
    save_area_config,
)
from kraken_df.fusion.geo import haversine_m
from kraken_df.models import AreaConfig, AtakTransportConfig, ServerAppConfig
from kraken_df.server.app import create_app


def _generate_test_ca_and_client_p12(password: bytes = b"atakatak") -> tuple[bytes, bytes]:
    """Generate realistic CA truststore .p12 and client mTLS .p12 in memory."""
    now = datetime.now(timezone.utc)

    ca_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Test-TAK-Root-CA")])
    ca_cert = (
        x509.CertificateBuilder()
        .subject_name(ca_name)
        .issuer_name(ca_name)
        .public_key(ca_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(ca_key, hashes.SHA256())
    )

    client_key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    client_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "kraken-df-fusion")])
    client_cert = (
        x509.CertificateBuilder()
        .subject_name(client_name)
        .issuer_name(ca_name)
        .public_key(client_key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=365))
        .sign(ca_key, hashes.SHA256())
    )

    enc = serialization.BestAvailableEncryption(password)
    client_p12 = pkcs12.serialize_key_and_certificates(
        name=b"kraken-df-fusion",
        key=client_key,
        cert=client_cert,
        cas=[ca_cert],
        encryption_algorithm=enc,
    )
    truststore_p12 = pkcs12.serialize_key_and_certificates(
        name=b"truststore-root",
        key=None,
        cert=None,
        cas=[ca_cert],
        encryption_algorithm=enc,
    )
    return client_p12, truststore_p12


def _build_atak_datapackage_zip(
    client_p12: bytes,
    truststore_p12: bytes,
    connect_string: str = "tak.example.org:8089:ssl",
    password: str = "atakatak",
) -> bytes:
    pref_xml = f"""<?xml version='1.0' encoding='ASCII' standalone='yes'?>
<preferences>
  <preference version="1" name="cot_streams">
    <entry key="count" class="class java.lang.Integer">1</entry>
    <entry key="description0" class="class java.lang.String">Field OpenTAKServer</entry>
    <entry key="enabled0" class="class java.lang.Boolean">true</entry>
    <entry key="connectString0" class="class java.lang.String">{connect_string}</entry>
    <entry key="caLocation0" class="class java.lang.String">cert/truststore-root.p12</entry>
    <entry key="caPassword0" class="class java.lang.String">{password}</entry>
    <entry key="clientPassword0" class="class java.lang.String">{password}</entry>
    <entry key="certificateLocation0" class="class java.lang.String">cert/kraken-df.p12</entry>
  </preference>
</preferences>
"""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("MANIFEST/manifest.xml", "<MissionPackageManifest version='2'/>")
        zf.writestr("takserver.pref", pref_xml)
        zf.writestr("certs/kraken-df.p12", client_p12)
        zf.writestr("certs/truststore-root.p12", truststore_p12)
    return buf.getvalue()


def test_parse_connect_string_variants() -> None:
    assert parse_connect_string("tak.local:8089:ssl") == ("tak.local", 8089, True)
    assert parse_connect_string("10.0.0.2:8087:tcp") == ("10.0.0.2", 8087, False)
    assert parse_connect_string("ssl://ots.myorg.net:8089") == ("ots.myorg.net", 8089, True)


def test_extract_atak_zip_and_upload_endpoints(tmp_path: Path) -> None:
    client_p12, trust_p12 = _generate_test_ca_and_client_p12(b"secret123")
    zip_bytes = _build_atak_datapackage_zip(
        client_p12, trust_p12, connect_string="ots.field.local:8089:ssl", password="secret123"
    )

    # 1. Direct extraction test
    res = extract_atak_data_package(zip_bytes, output_dir=tmp_path / "direct")
    assert res.host == "ots.field.local"
    assert res.port == 8089
    assert res.use_tls is True
    assert res.client_subject_cn == "kraken-df-fusion"
    assert res.ca_count >= 1
    assert Path(res.client_cert_path).exists()
    assert Path(res.client_key_path).exists()
    assert Path(res.ca_cert_path).exists()

    # 2. FastAPI .zip upload + verify mTLS SSLContext builds cleanly
    cfg = ServerAppConfig(
        db_path=":memory:",
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            tak_certs_dir=str(tmp_path / "api_certs"),
        ),
    )
    app = create_app(config=cfg)
    with TestClient(app) as client:
        resp = client.post(
            "/api/v1/atak/datapackage",
            files={"file": ("ots-mission.zip", zip_bytes, "application/zip")},
            data={"auto_enable": "true"},
        )
        assert resp.status_code == 200
        body = resp.json()
        assert body["config"]["tak_server_enabled"] is True
        assert body["config"]["tak_server_host"] == "ots.field.local"
        assert body["config"]["tak_server_port"] == 8089
        assert body["imported"]["client_subject_cn"] == "kraken-df-fusion"

        # Confirm AtakPublisher builds a real mTLS SSLContext from the extracted PEMs
        ssl_ctx = app.state.hub.atak._build_tls_context()
        assert ssl_ctx is not None

        # 3. Standalone .p12 + CA .p12 upload endpoint
        resp_p12 = client.post(
            "/api/v1/atak/p12",
            files={
                "client_p12": ("client.p12", client_p12, "application/x-pkcs12"),
                "ca_file": ("truststore.p12", trust_p12, "application/x-pkcs12"),
            },
            data={"password": "secret123", "host": "tak2.local", "port": "8089"},
        )
        assert resp_p12.status_code == 200
        assert resp_p12.json()["config"]["tak_server_host"] == "tak2.local"
        assert resp_p12.json()["imported"]["ca_count"] >= 1


def test_startup_autoload_datapackage(tmp_path: Path) -> None:
    client_p12, trust_p12 = _generate_test_ca_and_client_p12(b"atakatak")
    zip_bytes = _build_atak_datapackage_zip(client_p12, trust_p12, connect_string="boot.tak.local:8089:ssl")
    dp_file = tmp_path / "takserver.zip"
    dp_file.write_bytes(zip_bytes)

    cfg = ServerAppConfig(
        db_path=":memory:",
        atak=AtakTransportConfig(
            udp_multicast_enabled=False,
            tak_server_data_package=str(dp_file),
            tak_certs_dir=str(tmp_path / "boot_certs"),
        ),
    )
    app = create_app(config=cfg)
    assert app.state.hub.atak.config.tak_server_enabled is True
    assert app.state.hub.atak.config.tak_server_host == "boot.tak.local"
    assert app.state.hub.last_datapackage_info is not None


def test_area_config_persistence_and_vhf_uhf_presets(tmp_path: Path) -> None:
    # Verify VHF High (136-174) and UHF (400-470) coverage in default presets
    vhf_freqs = [p.freq_mhz for p in DEFAULT_VHF_UHF_PRESETS if 136.0 <= p.freq_mhz <= 174.0]
    uhf_freqs = [p.freq_mhz for p in DEFAULT_VHF_UHF_PRESETS if 400.0 <= p.freq_mhz <= 470.0]
    assert len(vhf_freqs) >= 5
    assert len(uhf_freqs) >= 4
    assert len(THAILAND_AREA_PRESETS) >= 5

    # Verify save/load persistence
    state_file = tmp_path / "area_config.json"
    cm = AreaConfig(name="Chiang Mai Field", center_lat=18.7883, center_lon=98.9853, zoom=13, baseline_km=12.0)
    save_area_config(cm, state_file)
    loaded = load_saved_area_config(state_file)
    assert loaded is not None
    assert loaded.name == "Chiang Mai Field"
    assert loaded.center_lat == pytest.approx(18.7883)

    # Verify API updates area and recenters 3-station simulator around Chiang Mai
    cfg = ServerAppConfig(db_path=":memory:", area_state_path=str(state_file))
    app = create_app(config=cfg)
    with TestClient(app) as client:
        put_resp = client.put("/api/v1/area", json=cm.model_dump())
        assert put_resp.status_code == 200
        sim_stations = put_resp.json()["simulator"]["stations"]
        assert len(sim_stations) == 3
        for st in sim_stations:
            dist_km = haversine_m(cm.center_lat, cm.center_lon, st["lat"], st["lon"]) / 1000.0
            assert 5.0 < dist_km < 9.0  # Circumradius for 12 km triangle is ~6.93 km
