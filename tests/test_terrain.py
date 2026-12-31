"""Comprehensive tests for Terrain Elevation Profile, Offline SRTM .hgt Reader, and Fresnel LOS Engine."""

from __future__ import annotations

import io
from pathlib import Path
import struct
import zipfile

from fastapi.testclient import TestClient

from kraken_df.fusion.terrain import (
    evaluate_terrain_los_from_profile,
    knife_edge_diffraction_loss_db,
    read_srtm_hgt_elevation,
    sample_path_points,
    srtm_tile_name,
)
from kraken_df.models import (
    AtakTransportConfig,
    DeploymentPlan,
    PlannedStation,
    ServerAppConfig,
)
from kraken_df.server.app import create_app


def _build_synthetic_hgt_bytes(
    n: int = 121,
    base_elev_m: int = 300,
    ridge_center_lat_frac: float = 0.80,
    ridge_center_lon_frac: float = 0.90,
    ridge_peak_m: int = 1450,
    ridge_sigma: float = 0.04,
) -> bytes:
    """Create a valid big-endian int16 SRTM .hgt grid with a Gaussian mountain ridge inside."""
    import math

    rows: list[bytes] = []
    for r in range(n):
        # Row 0 is lat_floor + 1.0, Row n-1 is lat_floor + 0.0
        lat_frac = 1.0 - (r / (n - 1))
        row_vals: list[int] = []
        for c in range(n):
            lon_frac = c / (n - 1)
            d2 = (lat_frac - ridge_center_lat_frac) ** 2 + (lon_frac - ridge_center_lon_frac) ** 2
            bump = (ridge_peak_m - base_elev_m) * math.exp(-d2 / (2.0 * ridge_sigma * ridge_sigma))
            row_vals.append(int(round(base_elev_m + bump)))
        rows.append(struct.pack(f">{n}h", *row_vals))
    return b"".join(rows)


def _make_config(tmp_path: Path) -> ServerAppConfig:
    return ServerAppConfig(
        db_path=str(tmp_path / "terrain.db"),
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


def test_srtm_tile_naming_and_binary_hgt_interpolation(tmp_path: Path) -> None:
    assert srtm_tile_name(13.7563, 100.5018) == "N13E100.hgt"
    assert srtm_tile_name(18.7883, 98.9853) == "N18E098.hgt"
    assert srtm_tile_name(7.0086, 100.4747) == "N07E100.hgt"

    # Build synthetic N18E098.hgt with 1,450m peak at (18.80, 98.90) and 300m valley elsewhere
    hgt_path = tmp_path / "N18E098.hgt"
    hgt_path.write_bytes(_build_synthetic_hgt_bytes(n=121, base_elev_m=300, ridge_center_lat_frac=0.80, ridge_center_lon_frac=0.90, ridge_peak_m=1450))

    peak_elev = read_srtm_hgt_elevation(hgt_path, 18.80, 98.90)
    valley_elev = read_srtm_hgt_elevation(hgt_path, 18.20, 98.20)
    assert peak_elev is not None and 1400.0 <= peak_elev <= 1460.0
    assert valley_elev is not None and 295.0 <= valley_elev <= 305.0


def test_fresnel_clear_vs_mountain_blocked_diffraction() -> None:
    assert knife_edge_diffraction_loss_db(-1.0) == 0.0
    assert knife_edge_diffraction_loss_db(0.0) > 5.5
    assert knife_edge_diffraction_loss_db(2.0) > 18.0

    # Path A: Clear hill-to-hill across a valley (10 km) -> 100% Fresnel CLEAR
    pts = sample_path_points(18.75, 98.85, 18.75, 98.95, num_samples=31)
    clear_elevs = [450.0] + [300.0] * 29 + [420.0]
    res_clear = evaluate_terrain_los_from_profile(
        lat1=18.75, lon1=98.85, rx_height_m=15.0,
        lat2=18.75, lon2=98.95, tx_height_m=2.0,
        freq_mhz=145.0, tx_power_dbm=37.0,
        sample_pts=pts, elevations_m=clear_elevs, elevation_source="test",
    )
    assert res_clear["los_status"] == "CLEAR"
    assert res_clear["diffraction_loss_db"] == 0.0
    assert res_clear["min_clearance_m"] > 100.0
    assert res_clear["rx_terrain_dbm"] == res_clear["rx_freespace_dbm"]

    # Path B: Flat valley to a 2m handheld at 145 MHz -> optical ray clear, ground grazes 1st Fresnel zone
    flat_elevs = [300.0] * 31
    res_partial = evaluate_terrain_los_from_profile(
        lat1=18.75, lon1=98.85, rx_height_m=30.0,
        lat2=18.75, lon2=98.95, tx_height_m=2.0,
        freq_mhz=145.0, tx_power_dbm=37.0,
        sample_pts=pts, elevations_m=flat_elevs, elevation_source="test",
    )
    assert res_partial["los_status"] == "FRESNEL_PARTIAL"
    assert res_partial["min_clearance_m"] > 0.0

    # Path C: 950m mountain ridge right in the middle -> BLOCKED with heavy diffraction loss
    blocked_elevs = [300.0] * 31
    blocked_elevs[15] = 950.0
    res_blk = evaluate_terrain_los_from_profile(
        lat1=18.75, lon1=98.85, rx_height_m=15.0,
        lat2=18.75, lon2=98.95, tx_height_m=2.0,
        freq_mhz=145.0, tx_power_dbm=37.0,
        sample_pts=pts, elevations_m=blocked_elevs, elevation_source="test",
    )
    assert res_blk["los_status"] == "BLOCKED"
    assert res_blk["min_clearance_m"] < -500.0
    assert res_blk["diffraction_loss_db"] > 20.0
    assert res_blk["rx_terrain_dbm"] < res_blk["rx_freespace_dbm"] - 20.0
    assert res_blk["worst_obstacle"] is not None
    assert res_blk["worst_obstacle"]["ground_m"] == 950.0


def test_offline_srtm_upload_and_terrain_profile_api(tmp_path: Path) -> None:
    app = create_app(_make_config(tmp_path))
    # Force strictly offline mode so test proves local SRTM .hgt is used without internet
    app.state.hub.terrain.allow_online = False

    # Synthetic N18E098.hgt with 1,450m mountain at (18.80, 98.90)
    hgt_bytes = _build_synthetic_hgt_bytes(
        n=121,
        base_elev_m=300,
        ridge_center_lat_frac=0.80,
        ridge_center_lon_frac=0.90,
        ridge_peak_m=1450,
        ridge_sigma=0.025,
    )
    zip_buf = io.BytesIO()
    with zipfile.ZipFile(zip_buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("N18E098.hgt", hgt_bytes)

    with TestClient(app) as client:
        # 1. Upload zipped SRTM tile
        r_up = client.post(
            "/api/v1/planner/srtm",
            files={"file": ("N18E098.hgt.zip", zip_buf.getvalue(), "application/zip")},
        )
        assert r_up.status_code == 200
        assert "N18E098.hgt" in r_up.json()["imported"]

        # 2. Check SRTM status
        r_st = client.get("/api/v1/planner/srtm/status")
        assert r_st.status_code == 200
        assert any(t["filename"] == "N18E098.hgt" for t in r_st.json()["srtm_tiles"])

        # 3. Set 2 planned stations (UHF 433.92 MHz):
        #    - DF-WEST sits on the West side of the 1450m ridge (blocked when looking East!)
        #    - DF-SOUTH sits on a 50m tower in the flat South valley (unobstructed line of sight!)
        plan = DeploymentPlan(
            plan_name="Chiang Mai Mountain Test",
            freq_mhz=433.92,
            tx_height_m=20.0,
            stations=[
                PlannedStation(station_id="kraken-1", callsign="DF-WEST", lat=18.80, lon=98.84, antenna_height_m=10.0),
                PlannedStation(station_id="kraken-2", callsign="DF-SOUTH", lat=18.70, lon=98.96, antenna_height_m=50.0),
            ],
        )
        r_plan = client.post("/api/v1/planner/analyze", json=plan.model_dump(mode="json"))
        assert r_plan.status_code == 200

        # 4. Compute terrain profile to target on East side of ridge (18.80, 98.96)
        r_prof = client.post("/api/v1/planner/terrain-profile", json={"lat": 18.80, "lon": 98.96, "num_samples": 35})
        assert r_prof.status_code == 200
        data = r_prof.json()
        assert data["blocked_count"] == 1
        assert data["clear_count"] == 1
        by_id = {s["station_id"]: s for s in data["stations"]}
        assert by_id["kraken-1"]["elevation_source"] == "srtm-local"
        assert by_id["kraken-1"]["los_status"] == "BLOCKED"
        assert by_id["kraken-1"]["max_terrain_m"] > 1200.0
        assert by_id["kraken-1"]["diffraction_loss_db"] > 20.0
        assert by_id["kraken-2"]["los_status"] == "CLEAR"
        assert by_id["kraken-2"]["diffraction_loss_db"] == 0.0
