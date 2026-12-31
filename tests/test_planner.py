"""Comprehensive tests for Pre-Field Site Deployment Planner (Geometry/GDOP, RLOS, UCA, ZIP & KMZ export)."""

from __future__ import annotations

import io
from pathlib import Path
import xml.etree.ElementTree as ET
import zipfile

from fastapi.testclient import TestClient
import yaml

from kraken_df.fusion.planner import (
    analyze_deployment_plan,
    build_default_triangle_plan,
    compute_uca_blueprint,
    radio_horizon_km,
)
from kraken_df.models import (
    AreaConfig,
    AtakTransportConfig,
    DeploymentPlan,
    PlannedStation,
    ServerAppConfig,
)
from kraken_df.server.app import create_app


def _make_config(tmp_path: Path) -> ServerAppConfig:
    return ServerAppConfig(
        db_path=str(tmp_path / "planner.db"),
        area_state_path=str(tmp_path / "area.json"),
        plan_state_path=str(tmp_path / "deployment_plan.json"),
        missions_dir=str(tmp_path / "missions"),
        tile_cache_dir=str(tmp_path / "tiles"),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=False,
        ),
    )


def test_uca_blueprint_and_radio_horizon_physics() -> None:
    vhf = compute_uca_blueprint(145.0)
    assert vhf["band"] == "VHF"
    assert 75.0 <= vhf["adj_spacing_cm"] <= 82.0
    assert 64.0 <= vhf["uca_radius_cm"] <= 70.0
    assert vhf["safe_freq_max_mhz"] > 175.0

    uhf = compute_uca_blueprint(433.92)
    assert uhf["band"] == "UHF"
    assert 24.0 <= uhf["adj_spacing_cm"] <= 28.0
    assert uhf["safe_freq_max_mhz"] > 500.0

    # 4.12 * (sqrt(10) + sqrt(1.5)) ≈ 18.08 km
    rlos = radio_horizon_km(10.0, 1.5)
    assert 17.5 <= rlos <= 18.6


def test_equilateral_vs_collinear_deployment_grading() -> None:
    area = AreaConfig(name="Bangkok", center_lat=13.7563, center_lon=100.5018, baseline_km=8.0)
    good_plan = build_default_triangle_plan(area, freq_mhz=145.0, baseline_km=8.0, antenna_height_m=12.0)
    good_res = analyze_deployment_plan(good_plan, grid_size=16)

    assert good_res["grade"] == "EXCELLENT"
    assert len(good_res["triangle_angles_deg"]) == 3
    assert all(55.0 <= ang <= 65.0 for ang in good_res["triangle_angles_deg"])
    assert good_res["summary"]["center_gdop"] < 2.0
    assert len(good_res["coverage_grid"]) == 16 * 16
    assert all(s["mgrs"].startswith("47P") for s in good_res["stations"])

    # Nearly collinear stations should be flagged as POOR with warning
    bad_plan = DeploymentPlan(
        plan_name="Collinear Bad Layout",
        freq_mhz=145.0,
        stations=[
            PlannedStation(station_id="kraken-1", callsign="S1", lat=13.7500, lon=100.4500),
            PlannedStation(station_id="kraken-2", callsign="S2", lat=13.7505, lon=100.5000),
            PlannedStation(station_id="kraken-3", callsign="S3", lat=13.7510, lon=100.5500),
        ],
    )
    bad_res = analyze_deployment_plan(bad_plan, grid_size=14)
    assert bad_res["grade"] == "POOR"
    assert min(bad_res["triangle_angles_deg"]) < 10.0


def test_planner_api_probe_persistence_and_zip_kmz_exports(tmp_path: Path) -> None:
    cfg = _make_config(tmp_path)
    app = create_app(cfg)
    with TestClient(app) as client:
        # 1. Initial GET returns default triangle plan + analysis
        r0 = client.get("/api/v1/planner?grid_size=16")
        assert r0.status_code == 200
        d0 = r0.json()
        assert len(d0["plan"]["stations"]) == 3
        assert d0["analysis"]["station_count"] == 3

        # 2. Auto-generate triangle at custom center (Chiang Mai) for UHF 433.92 MHz
        r_auto = client.post(
            "/api/v1/planner/auto-triangle",
            json={
                "center_lat": 18.7883,
                "center_lon": 98.9853,
                "baseline_km": 6.0,
                "freq_mhz": 433.920,
                "antenna_height_m": 15.0,
            },
        )
        assert r_auto.status_code == 200
        da = r_auto.json()
        assert da["analysis"]["grade"] == "EXCELLENT"
        assert da["analysis"]["uca_blueprint"]["band"] == "UHF"
        assert Path(cfg.plan_state_path).exists()

        # 3. Probe a hypothetical target at Chiang Mai center
        r_probe = client.post("/api/v1/planner/probe", json={"lat": 18.7883, "lon": 98.9853})
        assert r_probe.status_code == 200
        pr = r_probe.json()["probe"]
        assert pr["valid"] is True
        assert pr["mgrs"].startswith("47Q")
        assert pr["cep_m"] < 500.0
        assert pr["stations_in_los"] == 3
        assert len(pr["stations"]) == 3

        # 4. Export station.yaml bundle (.zip) and validate contents
        r_zip = client.get("/api/v1/planner/export.zip")
        assert r_zip.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_zip.content), "r") as zf:
            names = set(zf.namelist())
            assert {
                "kraken-1_station.yaml",
                "kraken-2_station.yaml",
                "kraken-3_station.yaml",
                "deployment_briefing.txt",
                "install_commands.sh",
            }.issubset(names)
            s1_yaml = yaml.safe_load(zf.read("kraken-1_station.yaml").decode("utf-8"))
            assert s1_yaml["station_id"] == "kraken-1"
            assert abs(s1_yaml["ant_spacing_m"] - da["analysis"]["uca_blueprint"]["kraken_ant_spacing_m"]) < 0.01

        # 5. Export deployment plan KMZ for ATAK / Google Earth
        r_kmz = client.get("/api/v1/planner/export.kmz")
        assert r_kmz.status_code == 200
        with zipfile.ZipFile(io.BytesIO(r_kmz.content), "r") as zf:
            assert "doc.kml" in zf.namelist()
            kml_xml = zf.read("doc.kml").decode("utf-8")
            root = ET.fromstring(kml_xml)
            assert root.tag.endswith("kml")
            assert "Planned DF Stations" in kml_xml
            assert "Radio Horizon (RLOS) Coverage" in kml_xml
