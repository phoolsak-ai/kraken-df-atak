"""Tests for ATAK CoT 2.0 XML generation and UDP transport delivery."""

from __future__ import annotations

import asyncio
import socket
from xml.etree import ElementTree as ET

import pytest

from kraken_df.atak.cot import (
    argb_to_signed_int,
    build_error_ellipse_cot,
    build_lob_cot,
    build_station_cot,
    build_target_cot,
)
from kraken_df.atak.publisher import AtakPublisher
from kraken_df.models import (
    AtakTransportConfig,
    BandType,
    ErrorEllipse,
    StationMode,
    StationStatus,
    TargetTrack,
    TrackState,
)


def _sample_station() -> StationStatus:
    return StationStatus(
        station_id="kraken-1",
        callsign="DF-ALPHA",
        mode=StationMode.MOBILE,
        lat=13.8150,
        lon=100.4600,
        alt_m=20.0,
        heading_deg=88.5,
        speed_mps=12.4,
        freq_mhz=145.000,
        ant_spacing_m=0.78,
        last_bearing_deg=135.2,
        last_confidence=8.7,
        last_power_db=-38.0,
    )


def _sample_track() -> TargetTrack:
    return TargetTrack(
        track_id="RF-001",
        callsign="UHF-433.920MHz-01",
        freq_mhz=433.920,
        band=BandType.UHF,
        state=TrackState.CONFIRMED,
        lat=13.7580,
        lon=100.5180,
        ellipse=ErrorEllipse(semi_major_m=320.0, semi_minor_m=140.0, angle_deg=42.0, cep_m=230.0),
        gdop=1.45,
        rms_residual_deg=1.8,
        avg_confidence=8.4,
        max_power_db=-36.5,
        num_stations=3,
        hit_count=5,
    )


def test_station_and_lob_cot_xml_validity() -> None:
    cfg = AtakTransportConfig()
    st = _sample_station()

    st_xml = build_station_cot(st, cfg)
    root = ET.fromstring(st_xml)
    assert root.tag == "event"
    assert root.attrib["version"] == "2.0"
    assert root.attrib["uid"] == "KRAKEN-DF-STATION-kraken-1"
    assert root.attrib["type"] == "a-f-G-E-S"
    point = root.find("point")
    assert point is not None
    assert float(point.attrib["lat"]) == pytest.approx(13.8150, abs=1e-5)
    assert root.find("detail/contact").attrib["callsign"] == "DF-ALPHA"

    lob_xml = build_lob_cot(st, cfg)
    assert lob_xml is not None
    lob_root = ET.fromstring(lob_xml)
    assert lob_root.attrib["type"] == "u-d-f"
    links = lob_root.findall("detail/link")
    assert len(links) == 2
    assert lob_root.find("detail/archive") is None  # Must not permanently stick in ATAK


def test_target_and_error_ellipse_cot_xml_validity() -> None:
    cfg = AtakTransportConfig(target_cot_type="a-h-G-E-S")
    trk = _sample_track()

    tgt_xml = build_target_cot(trk, cfg)
    root = ET.fromstring(tgt_xml)
    assert root.attrib["type"] == "a-h-G-E-S"
    assert root.attrib["uid"] == "KRAKEN-DF-TARGET-RF-001"
    point = root.find("point")
    assert point is not None
    assert float(point.attrib["ce"]) == pytest.approx(230.0)
    assert "433.9200 MHz" in (root.find("detail/remarks").text or "")

    ell_xml = build_error_ellipse_cot(trk, cfg)
    ell_root = ET.fromstring(ell_xml)
    assert ell_root.attrib["type"] == "u-d-f"
    links = ell_root.findall("detail/link")
    assert len(links) == 25  # 24 vertices + closing point
    assert links[0].attrib["point"] == links[-1].attrib["point"]


def test_argb_signed_int_encoding() -> None:
    # Fully opaque red (0xFFFF0000) -> -65536
    assert argb_to_signed_int(255, 255, 0, 0) == -65536


@pytest.mark.asyncio
async def test_udp_unicast_cot_delivery() -> None:
    # Bind ephemeral localhost UDP receiver simulating ATAK EUD
    rx_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    rx_sock.bind(("127.0.0.1", 0))
    rx_sock.settimeout(2.0)
    port = rx_sock.getsockname()[1]

    cfg = AtakTransportConfig(
        enabled=True,
        udp_multicast_enabled=False,
        udp_unicast_enabled=True,
        udp_unicast_targets=[f"127.0.0.1:{port}"],
        tak_server_enabled=False,
        publish_error_ellipse=True,
    )
    pub = AtakPublisher(cfg)
    try:
        await pub.publish_track(_sample_track(), force=True)
        await asyncio.sleep(0.05)

        pkt1, _ = rx_sock.recvfrom(65535)
        pkt2, _ = rx_sock.recvfrom(65535)
        root1 = ET.fromstring(pkt1.decode("utf-8"))
        root2 = ET.fromstring(pkt2.decode("utf-8"))
        uids = {root1.attrib["uid"], root2.attrib["uid"]}
        assert "KRAKEN-DF-TARGET-RF-001" in uids
        assert "KRAKEN-DF-ELLIPSE-RF-001" in uids
        assert pub.packets_sent == 2
    finally:
        await pub.close()
        rx_sock.close()
