"""Tests for KrakenSDR Edge Agent DOA parser, heading math, and settings.json tuning."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from kraken_df.edge.gps_heading import PoseProvider, compute_true_bearing
from kraken_df.edge.kraken_client import KrakenLocalClient, parse_doa_payload
from kraken_df.models import StationMode, StationTuneCommand


def test_parse_krakensdr_doa_value_csv() -> None:
    sample_csv = (
        "1735550000000, 127.5, 9.42, -28.3, 145000000, UCA, 45, kraken-1, "
        "13.8150, 100.4600, 92.0, 95.5, Compass\n"
    )
    readings = parse_doa_payload(sample_csv, invert_doa=False)
    assert len(readings) == 1
    r = readings[0]
    assert r.doa_deg == pytest.approx(127.5)
    assert r.confidence == pytest.approx(9.42)
    assert r.power_db == pytest.approx(-28.3)
    assert r.freq_mhz == pytest.approx(145.0)
    assert r.gps_lat == pytest.approx(13.8150)
    assert r.gps_lon == pytest.approx(100.4600)
    assert r.compass_heading_deg == pytest.approx(95.5)


def test_parse_krakensdr_multi_vfo_and_invert() -> None:
    multi_csv = (
        "1735550000000, 30.0, 7.1, -35.0, 145000000, UCA\n"
        "1735550000000, 90.0, 6.4, -41.0, 433920000, UCA\n"
    )
    readings = parse_doa_payload(multi_csv, invert_doa=True)
    assert len(readings) == 2
    assert readings[0].doa_deg == pytest.approx(330.0)
    assert readings[1].doa_deg == pytest.approx(270.0)
    assert readings[1].freq_mhz == pytest.approx(433.92)


def test_mobile_pose_and_true_bearing_calibration() -> None:
    pose = PoseProvider(
        mode=StationMode.MOBILE,
        fixed_lat=13.0,
        fixed_lon=100.0,
        gps_source="kraken",
    )
    csv_line = "1735550000000, 45.0, 8.0, -30.0, 433920000, UCA, 20, k3, 13.70, 100.52, 180.0, 182.0"
    rd = parse_doa_payload(csv_line)[0]
    pose.update_from_kraken(rd)
    p = pose.get_pose()
    assert p.lat == pytest.approx(13.70)
    assert p.lon == pytest.approx(100.52)
    assert p.heading_deg == pytest.approx(182.0)

    true_brg = compute_true_bearing(
        doa_relative_deg=rd.doa_deg,
        station_heading_deg=p.heading_deg,
        cal_offset_deg=-2.0,
        magnetic_declination_deg=0.0,
    )
    assert true_brg == pytest.approx(225.0)


@pytest.mark.asyncio
async def test_apply_tune_command_updates_settings_json(tmp_path: Path) -> None:
    settings_file = tmp_path / "settings.json"
    settings_file.write_text(
        json.dumps({"center_freq": 145.0, "ant_spacing_meters": 0.78, "keep_me": True}),
        encoding="utf-8",
    )
    client = KrakenLocalClient(settings_path=str(settings_file))
    try:
        cmd = StationTuneCommand(freq_mhz=433.920, ant_spacing_m=0.26, gain_db=32.8)
        res = await client.apply_tune_command(cmd)
        assert res["ok"] is True
        updated = json.loads(settings_file.read_text(encoding="utf-8"))
        assert updated["center_freq"] == pytest.approx(433.92)
        assert updated["vfo_freq_0"] == 433920000
        assert updated["ant_spacing_meters"] == pytest.approx(0.26)
        assert updated["uniform_gain"] == pytest.approx(32.8)
        assert updated["keep_me"] is True
    finally:
        await client.close()
