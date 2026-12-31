"""Pre-Field Site Deployment Planner: Geometry/GDOP/CEP analysis, RLOS horizon, UCA blueprint, and YAML/KMZ export."""

from __future__ import annotations

import io
import math
from typing import Any, Optional
import xml.etree.ElementTree as ET
import zipfile

import numpy as np
import yaml

from kraken_df.fusion.geo import (
    destination_point,
    enu_to_wgs84,
    haversine_m,
    initial_bearing_deg,
    wgs84_to_enu,
    wrap_angle_360,
)
from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.models import (
    AreaConfig,
    DeploymentPlan,
    PlannedStation,
    StationMode,
    classify_band,
    recommended_uca_spacing_m,
)

SPEED_OF_LIGHT_MHZ_M = 299.792458
CHI2_95_SCALE = math.sqrt(5.991)  # 2.4477 for 2-DOF 95% confidence ellipse


def radio_horizon_km(rx_height_m: float, tx_height_m: float = 1.5) -> float:
    """Standard 4/3 Earth-radius VHF/UHF radio line-of-sight horizon in kilometers."""
    return round(4.12 * (math.sqrt(max(0.5, rx_height_m)) + math.sqrt(max(0.5, tx_height_m))), 2)


def compute_uca_blueprint(freq_mhz: float, fraction_lambda: float = 0.38) -> dict[str, Any]:
    """Calculate exact 5-element Uniform Circular Array (UCA) dimensions & safe frequency range."""
    wavelength_m = SPEED_OF_LIGHT_MHZ_M / freq_mhz
    adj_spacing_m = wavelength_m * fraction_lambda
    # For a regular pentagon (5 antennas), chord s = 2 * R * sin(36 deg)
    radius_m = adj_spacing_m / (2.0 * math.sin(math.radians(36.0)))
    diameter_m = 2.0 * radius_m
    # Spatial aliasing occurs above s = 0.50 * lambda (safe upper bound = 0.48 * lambda)
    max_safe_freq_mhz = (0.48 * SPEED_OF_LIGHT_MHZ_M) / adj_spacing_m
    min_eff_freq_mhz = (0.12 * SPEED_OF_LIGHT_MHZ_M) / adj_spacing_m

    return {
        "freq_mhz": round(freq_mhz, 4),
        "band": classify_band(freq_mhz).value,
        "wavelength_m": round(wavelength_m, 3),
        "adj_spacing_m": round(adj_spacing_m, 3),
        "adj_spacing_cm": round(adj_spacing_m * 100.0, 1),
        "uca_radius_m": round(radius_m, 3),
        "uca_radius_cm": round(radius_m * 100.0, 1),
        "uca_diameter_cm": round(diameter_m * 100.0, 1),
        "ground_plane_diameter_cm": round((diameter_m + 0.25 * wavelength_m) * 100.0, 1),
        "safe_freq_min_mhz": round(min_eff_freq_mhz, 2),
        "safe_freq_max_mhz": round(max_safe_freq_mhz, 2),
        "kraken_ant_spacing_m": round(adj_spacing_m, 3),
    }


def build_default_triangle_plan(
    area: AreaConfig,
    freq_mhz: float = 145.000,
    baseline_km: Optional[float] = None,
    antenna_height_m: float = 10.0,
) -> DeploymentPlan:
    """Auto-generate an optimal equilateral 3-station triangle around an operating area."""
    bl_km = baseline_km if (baseline_km is not None and baseline_km > 0.2) else area.baseline_km
    radius_m = max(300.0, (bl_km * 1000.0) / math.sqrt(3.0))
    angles = [
        ("kraken-1", "DF-ALPHA", 0.0, StationMode.FIXED),
        ("kraken-2", "DF-BRAVO", 120.0, StationMode.FIXED),
        ("kraken-3", "DF-CHARLIE", 240.0, StationMode.MOBILE),
    ]
    stations: list[PlannedStation] = []
    for st_id, cs, az, mode in angles:
        lat, lon = destination_point(area.center_lat, area.center_lon, az, radius_m)
        stations.append(
            PlannedStation(
                station_id=st_id,
                callsign=cs,
                lat=round(lat, 6),
                lon=round(lon, 6),
                antenna_height_m=2.5 if mode == StationMode.MOBILE else antenna_height_m,
                mode=mode,
                bearing_sigma_deg=3.0,
            )
        )
    return DeploymentPlan(
        plan_name=f"Deployment Plan — {area.name}",
        freq_mhz=freq_mhz,
        stations=stations,
        probe_lat=round(area.center_lat, 6),
        probe_lon=round(area.center_lon, 6),
    )


def evaluate_point_geometry(
    stations: list[PlannedStation],
    target_lat: float,
    target_lon: float,
    freq_mhz: float = 145.0,
    tx_height_m: float = 1.5,
    tx_power_dbm: float = 37.0,
) -> dict[str, Any]:
    """Compute Cramér-Rao 95% Error Ellipse, CEP, GDOP, RLOS, and link budget at a single point."""
    if len(stations) < 2:
        return {"valid": False, "reason": "Requires at least 2 stations"}

    # Work in local ENU centered at target
    fisher = np.zeros((2, 2), dtype=float)
    per_station: list[dict[str, Any]] = []
    bearings_from_target: list[float] = []

    for st in stations:
        e_s, n_s = wgs84_to_enu(st.lat, st.lon, target_lat, target_lon)
        dist_m = max(math.hypot(e_s, n_s), 50.0)
        dist_km = dist_m / 1000.0
        az_st_to_tgt = initial_bearing_deg(st.lat, st.lon, target_lat, target_lon)
        az_tgt_to_st = wrap_angle_360(az_st_to_tgt + 180.0)
        bearings_from_target.append(az_tgt_to_st)

        # Unit vector perpendicular to line of bearing
        az_rad = math.radians(az_st_to_tgt)
        n_vec = np.array([math.cos(az_rad), -math.sin(az_rad)], dtype=float)
        sigma_rad = math.radians(max(0.5, st.bearing_sigma_deg))
        # Fisher information weight = 1 / (sigma_rad * r)^2
        inv_var = 1.0 / max((sigma_rad * dist_m) ** 2, 1.0)
        fisher += inv_var * np.outer(n_vec, n_vec)

        rlos_km = radio_horizon_km(st.antenna_height_m, tx_height_m)
        in_los = dist_km <= rlos_km
        fspl_db = 20.0 * math.log10(max(dist_km, 0.05)) + 20.0 * math.log10(freq_mhz) + 32.44
        est_rx_dbm = round(tx_power_dbm - fspl_db, 1)

        per_station.append(
            {
                "station_id": st.station_id,
                "callsign": st.callsign,
                "distance_km": round(dist_km, 2),
                "azimuth_deg": round(az_st_to_tgt, 1),
                "rlos_km": rlos_km,
                "in_los": in_los,
                "est_rx_dbm": est_rx_dbm,
            }
        )

    # Compute covariance matrix from Fisher Information
    det = float(np.linalg.det(fisher))
    if det <= 1e-18:
        return {
            "valid": False,
            "lat": round(target_lat, 6),
            "lon": round(target_lon, 6),
            "mgrs": wgs84_to_mgrs(target_lat, target_lon),
            "cep_m": 99999.0,
            "gdop": 99.0,
            "reason": "Collinear geometry (bearing rays nearly parallel)",
            "stations": per_station,
        }

    cov = np.linalg.inv(fisher)
    eigvals, eigvecs = np.linalg.eigh(cov)
    eigvals = np.maximum(eigvals, 1.0)
    idx_maj = int(np.argmax(eigvals))
    idx_min = 1 - idx_maj

    semi_major_m = min(50000.0, CHI2_95_SCALE * math.sqrt(float(eigvals[idx_maj])))
    semi_minor_m = min(50000.0, CHI2_95_SCALE * math.sqrt(float(eigvals[idx_min])))
    v_maj = eigvecs[:, idx_maj]
    angle_deg = wrap_angle_360(math.degrees(math.atan2(float(v_maj[0]), float(v_maj[1]))))
    cep_m = 0.5 * (semi_major_m + semi_minor_m)

    # Normalized GDOP relative to ideal orthogonal intersection at mean range
    mean_range_m = float(np.mean([s["distance_km"] * 1000.0 for s in per_station]))
    mean_sigma_rad = math.radians(float(np.mean([st.bearing_sigma_deg for st in stations])))
    ideal_1sig = max(mean_range_m * mean_sigma_rad / math.sqrt(len(stations) / 2.0), 1.0)
    gdop = min(50.0, math.sqrt(float(np.trace(cov))) / ideal_1sig)

    # Best crossing angle among pairs (ideal = 90 deg)
    best_cross = 0.0
    for i in range(len(bearings_from_target)):
        for j in range(i + 1, len(bearings_from_target)):
            diff = abs((bearings_from_target[i] - bearings_from_target[j] + 180.0) % 360.0 - 180.0)
            cross = min(diff, 180.0 - diff)
            if cross > best_cross:
                best_cross = cross

    los_count = sum(1 for s in per_station if s["in_los"])
    return {
        "valid": True,
        "lat": round(target_lat, 6),
        "lon": round(target_lon, 6),
        "mgrs": wgs84_to_mgrs(target_lat, target_lon),
        "semi_major_m": round(semi_major_m, 1),
        "semi_minor_m": round(semi_minor_m, 1),
        "angle_deg": round(angle_deg, 1),
        "cep_m": round(cep_m, 1),
        "gdop": round(gdop, 2),
        "best_crossing_deg": round(best_cross, 1),
        "stations_in_los": los_count,
        "stations": per_station,
    }


def analyze_deployment_plan(
    plan: DeploymentPlan,
    grid_size: int = 24,
    span_km: Optional[float] = None,
) -> dict[str, Any]:
    """Analyze a proposed multi-station deployment: geometry, baselines, 2D CEP/GDOP grid, RLOS, UCA blueprint."""
    uca = compute_uca_blueprint(plan.freq_mhz)
    enriched_stations = []
    for st in plan.stations:
        enriched_stations.append(
            {
                **st.model_dump(mode="json"),
                "mgrs": wgs84_to_mgrs(st.lat, st.lon),
                "rlos_km": radio_horizon_km(st.antenna_height_m, plan.tx_height_m),
            }
        )

    if len(plan.stations) < 2:
        return {
            "plan_name": plan.plan_name,
            "freq_mhz": plan.freq_mhz,
            "station_count": len(plan.stations),
            "grade": "INCOMPLETE",
            "warnings": ["ต้องวางอย่างน้อย 2 สถานี (แนะนำ 3 สถานีรูปสามเหลี่ยมด้านเท่าเพื่อตัด Multipath)"],
            "stations": enriched_stations,
            "baselines": [],
            "triangle_angles_deg": [],
            "uca_blueprint": uca,
            "coverage_grid": [],
            "cell_radius_m": 400.0,
            "summary": {},
            "probe": None,
        }

    # Pairwise baselines
    baselines: list[dict[str, Any]] = []
    dists_km: list[float] = []
    for i in range(len(plan.stations)):
        for j in range(i + 1, len(plan.stations)):
            a, b = plan.stations[i], plan.stations[j]
            d_km = haversine_m(a.lat, a.lon, b.lat, b.lon) / 1000.0
            dists_km.append(d_km)
            baselines.append(
                {
                    "from_id": a.station_id,
                    "from_callsign": a.callsign,
                    "to_id": b.station_id,
                    "to_callsign": b.callsign,
                    "distance_km": round(d_km, 2),
                    "bearing_deg": round(initial_bearing_deg(a.lat, a.lon, b.lat, b.lon), 1),
                }
            )

    min_bl = min(dists_km) if dists_km else 0.0
    max_bl = max(dists_km) if dists_km else 0.0

    # Triangle interior angles (when 3 stations)
    tri_angles: list[float] = []
    if len(plan.stations) == 3 and min_bl > 0.005:
        a_km, b_km, c_km = dists_km[0], dists_km[1], dists_km[2]
        # Law of cosines with clamping
        for s1, s2, opp in ((a_km, b_km, c_km), (a_km, c_km, b_km), (b_km, c_km, a_km)):
            cos_v = max(-1.0, min(1.0, (s1 * s1 + s2 * s2 - opp * opp) / max(2.0 * s1 * s2, 1e-9)))
            tri_angles.append(round(math.degrees(math.acos(cos_v)), 1))

    # Build 2D CEP / GDOP coverage grid (vectorized NumPy Fisher Information)
    ref_lat = float(np.mean([s.lat for s in plan.stations]))
    ref_lon = float(np.mean([s.lon for s in plan.stations]))
    st_xy = np.array([wgs84_to_enu(s.lat, s.lon, ref_lat, ref_lon) for s in plan.stations], dtype=float)
    st_sigmas = np.array([math.radians(max(0.5, s.bearing_sigma_deg)) for s in plan.stations], dtype=float)
    st_rlos_m = np.array(
        [radio_horizon_km(s.antenna_height_m, plan.tx_height_m) * 1000.0 for s in plan.stations],
        dtype=float,
    )

    if span_km is not None and span_km > 0:
        half_span_m = span_km * 500.0
    else:
        max_rad = float(np.max(np.hypot(st_xy[:, 0], st_xy[:, 1])))
        half_span_m = max(2500.0, min(40000.0, max_rad * 2.1))

    gs = max(12, min(40, grid_size))
    xs = np.linspace(-half_span_m, half_span_m, gs)
    ys = np.linspace(-half_span_m, half_span_m, gs)
    ee, nn = np.meshgrid(xs, ys)

    f00 = np.zeros_like(ee, dtype=float)
    f01 = np.zeros_like(ee, dtype=float)
    f11 = np.zeros_like(ee, dtype=float)
    los_cnt = np.zeros_like(ee, dtype=int)
    mean_range = np.zeros_like(ee, dtype=float)

    for i in range(len(plan.stations)):
        de = ee - st_xy[i, 0]
        dn = nn - st_xy[i, 1]
        r2 = np.maximum(de * de + dn * dn, 50.0 * 50.0)
        r = np.sqrt(r2)
        mean_range += r / len(plan.stations)
        los_cnt += (r <= st_rlos_m[i]).astype(int)

        # Perpendicular unit vector: [dn/r, -de/r]
        nx = dn / r
        ny = -de / r
        w = 1.0 / np.maximum((st_sigmas[i] ** 2) * r2, 1.0)
        f00 += w * nx * nx
        f01 += w * nx * ny
        f11 += w * ny * ny

    det = f00 * f11 - f01 * f01
    trace_f = f00 + f11
    # Eigenvalues of 2x2 inverse Fisher (covariance)
    disc = np.sqrt(np.maximum(0.0, (f00 - f11) ** 2 + 4.0 * f01 * f01))
    lam_max_f = np.maximum(0.5 * (trace_f + disc), 1e-18)
    lam_min_f = np.maximum(0.5 * (trace_f - disc), 1e-18)

    # Covariance eigenvalues are 1/lam_min_f and 1/lam_max_f
    valid_mask = det > 1e-16
    s_maj = np.where(valid_mask, np.minimum(25000.0, CHI2_95_SCALE / np.sqrt(lam_min_f)), 25000.0)
    s_min = np.where(valid_mask, np.minimum(25000.0, CHI2_95_SCALE / np.sqrt(lam_max_f)), 25000.0)
    cep_grid = 0.5 * (s_maj + s_min)

    mean_sigma_rad = float(np.mean(st_sigmas))
    ideal_1sig = np.maximum(mean_range * mean_sigma_rad / math.sqrt(len(plan.stations) / 2.0), 1.0)
    trace_cov = np.where(valid_mask, (1.0 / lam_min_f) + (1.0 / lam_max_f), 1e12)
    gdop_grid = np.minimum(50.0, np.sqrt(trace_cov) / ideal_1sig)

    cell_step_m = (2.0 * half_span_m) / max(gs - 1, 1)
    cell_radius_m = round(cell_step_m * 0.65, 1)

    coverage_grid: list[list[float]] = []
    for r_i in range(gs):
        for c_i in range(gs):
            lat_c, lon_c = enu_to_wgs84(float(ee[r_i, c_i]), float(nn[r_i, c_i]), ref_lat, ref_lon)
            coverage_grid.append(
                [
                    round(lat_c, 5),
                    round(lon_c, 5),
                    round(float(cep_grid[r_i, c_i]), 1),
                    round(float(gdop_grid[r_i, c_i]), 2),
                    int(los_cnt[r_i, c_i]),
                ]
            )

    # Center point & overall layout grading
    center_eval = evaluate_point_geometry(
        plan.stations, ref_lat, ref_lon, plan.freq_mhz, plan.tx_height_m, plan.tx_power_dbm
    )
    sweet_pct = round(float(np.mean(cep_grid <= 500.0)) * 100.0, 1)
    median_cep = round(float(np.median(cep_grid)), 1)
    best_cep = round(float(np.min(cep_grid)), 1)

    warnings: list[str] = []
    grade = "EXCELLENT"
    if len(plan.stations) == 2:
        warnings.append("มีเพียง 2 สถานี: ไม่สามารถตัดสัญญาณสะท้อน (Multipath) และจะมีจุดบอดตามแนวเส้นเชื่อมระหว่าง 2 สถานี")
        grade = "FAIR"
    if min_bl < 0.3:
        warnings.append(f"ระยะห่างสถานีใกล้เกินไป ({min_bl:.2f} กม.) — แนะนำอย่างน้อย 1–10 กม. เพื่อลด GDOP")
        grade = "POOR"
    if tri_angles and min(tri_angles) < 25.0:
        warnings.append(
            f"รูปสามเหลี่ยมแบนใกล้เส้นตรง (มุมต่ำสุด {min(tri_angles):.1f}°) — ควรขยับสถานีให้มุมแต่ละด้านอยู่ระหว่าง 40°–90°"
        )
        grade = "POOR"
    elif tri_angles and min(tri_angles) < 40.0 and grade == "EXCELLENT":
        warnings.append(f"มุมสามเหลี่ยมค่อนข้างแคบ ({min(tri_angles):.1f}°) — ขยับให้ใกล้สามเหลี่ยมด้านเท่าจะแม่นขึ้น")
        grade = "GOOD"

    min_rlos = min(s["rlos_km"] for s in enriched_stations)
    if max_bl > min_rlos * 1.6:
        warnings.append(
            f"ระยะฐานสถานี ({max_bl:.1f} กม.) กว้างกว่าระยะสายตาวิทยุ (RLOS ~{min_rlos:.1f} กม.) — ควรเพิ่มความสูงเสาหรือขยับสถานีเข้าใกล้กัน"
        )
        if grade == "EXCELLENT":
            grade = "GOOD"
        elif grade == "GOOD":
            grade = "FAIR"

    if not warnings:
        warnings.append("โครงสร้างการวางสถานียอดเยี่ยม (สามเหลี่ยมสมดุล GDOP ต่ำ เหมาะสมต่อการตัดพิกัดจริง)")

    probe_res = None
    if plan.probe_lat is not None and plan.probe_lon is not None:
        probe_res = evaluate_point_geometry(
            plan.stations,
            plan.probe_lat,
            plan.probe_lon,
            plan.freq_mhz,
            plan.tx_height_m,
            plan.tx_power_dbm,
        )

    return {
        "plan_name": plan.plan_name,
        "freq_mhz": plan.freq_mhz,
        "station_count": len(plan.stations),
        "grade": grade,
        "warnings": warnings,
        "stations": enriched_stations,
        "baselines": baselines,
        "triangle_angles_deg": tri_angles,
        "uca_blueprint": uca,
        "coverage_grid": coverage_grid,
        "cell_radius_m": cell_radius_m,
        "summary": {
            "center_lat": round(ref_lat, 6),
            "center_lon": round(ref_lon, 6),
            "center_mgrs": wgs84_to_mgrs(ref_lat, ref_lon),
            "center_cep_m": center_eval.get("cep_m"),
            "center_gdop": center_eval.get("gdop"),
            "min_baseline_km": round(min_bl, 2),
            "max_baseline_km": round(max_bl, 2),
            "best_cep_m": best_cep,
            "median_cep_m": median_cep,
            "sweet_spot_500m_pct": sweet_pct,
        },
        "probe": probe_res,
    }


def build_deployment_station_bundle_zip(plan: DeploymentPlan) -> bytes:
    """Export ready-to-deploy station.yaml files, install commands, and briefing summary as a ZIP."""
    analysis = analyze_deployment_plan(plan, grid_size=16)
    uca = analysis["uca_blueprint"]
    ant_sp = uca["kraken_ant_spacing_m"]

    buf = io.BytesIO()
    install_lines = [
        "#!/usr/bin/env bash",
        "# Ready-to-run 1-Command Raspberry Pi Setup for each planned station",
        f"# Plan: {plan.plan_name} | Freq: {plan.freq_mhz:.3f} MHz | UCA Spacing: {ant_sp:.3f} m",
        "",
    ]
    summary_lines = [
        f"=== FIELD DEPLOYMENT BRIEFING: {plan.plan_name} ===",
        f"Target Frequency : {plan.freq_mhz:.3f} MHz ({uca['band']})",
        f"UCA 5-Ant Array  : Radius = {uca['uca_radius_cm']} cm | Adj Spacing = {uca['adj_spacing_cm']} cm | Safe Band = {uca['safe_freq_min_mhz']}-{uca['safe_freq_max_mhz']} MHz",
        f"Geometry Grade   : {analysis['grade']}",
        "",
        "--- PLANNED STATIONS ---",
    ]

    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        pi_user = (plan.pi_username or "krakenrf").strip() or "krakenrf"
        for st_info, st in zip(analysis["stations"], plan.stations):
            cfg_dict = {
                "station_id": st.station_id,
                "callsign": st.callsign,
                "mode": st.mode.value,
                "fixed_lat": round(st.lat, 6),
                "fixed_lon": round(st.lon, 6),
                "fixed_alt_m": round(st.antenna_height_m, 1),
                "fixed_heading_deg": 0.0,
                "cal_offset_deg": 0.0,
                "magnetic_declination_deg": -0.5,
                "invert_doa": False,
                "gps_source": "gpsd",
                "gpsd_host": "127.0.0.1",
                "gpsd_port": 2947,
                "kraken_doa_url": "http://127.0.0.1:8081/DOA_value.html",
                "kraken_settings_path": f"/home/{pi_user}/krakensdr_doa/krakensdr_doa/_share/settings.json",
                "server_ws_url": f"ws://{plan.server_host}:{plan.server_port}/ws/station/{st.station_id}",
                "server_http_url": f"http://{plan.server_host}:{plan.server_port}/api/v1/bearings",
                "poll_interval_sec": 0.5,
                "timesync_interval_sec": 10.0,
                "min_confidence": 1.5,
                "min_power_db": -95.0,
                "ant_spacing_m": ant_sp,
            }
            yaml_text = (
                f"# Auto-generated by KrakenDF Site Deployment Planner ({plan.plan_name})\n"
                f"# MGRS: {st_info['mgrs']} | Antenna Height: {st.antenna_height_m}m | RLOS: {st_info['rlos_km']} km\n"
                + yaml.safe_dump(cfg_dict, sort_keys=False, allow_unicode=True)
            )
            zf.writestr(f"{st.station_id}_station.yaml", yaml_text.encode("utf-8"))

            summary_lines.append(
                f"  - {st.callsign} ({st.station_id}, {st.mode.value.upper()}): "
                f"{st.lat:.6f}, {st.lon:.6f} | MGRS {st_info['mgrs']} | Ant H={st.antenna_height_m}m | RLOS={st_info['rlos_km']}km"
            )
            install_lines.append(f"# --- {st.callsign} ({st.station_id}) ---")
            install_lines.append(
                f"sudo bash deploy/install_pi.sh --station-id {st.station_id} --callsign {st.callsign} "
                f"--server-ip {plan.server_host} --server-port {plan.server_port} --user {pi_user} "
                f"--mode {st.mode.value} --lat {st.lat:.6f} --lon {st.lon:.6f} --gps-mode pps"
            )
            install_lines.append("")

        summary_lines.append("")
        summary_lines.append("--- BASELINES ---")
        for bl in analysis["baselines"]:
            summary_lines.append(
                f"  - {bl['from_callsign']} <-> {bl['to_callsign']}: {bl['distance_km']} km (Az {bl['bearing_deg']} deg)"
            )
        summary_lines.append("")
        summary_lines.append("--- NOTES & WARNINGS ---")
        for w in analysis["warnings"]:
            summary_lines.append(f"  * {w}")

        zf.writestr("deployment_briefing.txt", "\n".join(summary_lines).encode("utf-8"))
        zf.writestr("install_commands.sh", "\n".join(install_lines).encode("utf-8"))

    return buf.getvalue()


def build_deployment_kml(plan: DeploymentPlan) -> str:
    """Build a KML 2.2 document of planned DF sites, baseline triangle, and RLOS rings for ATAK/Google Earth."""
    analysis = analyze_deployment_plan(plan, grid_size=14)
    uca = analysis["uca_blueprint"]

    kml = ET.Element("kml", {"xmlns": "http://www.opengis.net/kml/2.2"})
    doc = ET.SubElement(kml, "Document")
    ET.SubElement(doc, "name").text = plan.plan_name
    ET.SubElement(doc, "description").text = (
        f"Grade: {analysis['grade']} | Freq: {plan.freq_mhz:.3f} MHz | "
        f"UCA Radius: {uca['uca_radius_cm']} cm (Spacing {uca['adj_spacing_cm']} cm)"
    )

    # Styles
    st_style = ET.SubElement(doc, "Style", {"id": "plannedSite"})
    ist = ET.SubElement(st_style, "IconStyle")
    ET.SubElement(ist, "color").text = "ff34d399"
    ET.SubElement(ist, "scale").text = "1.2"

    bl_style = ET.SubElement(doc, "Style", {"id": "baselineLine"})
    ls = ET.SubElement(bl_style, "LineStyle")
    ET.SubElement(ls, "color").text = "ccffd322"
    ET.SubElement(ls, "width").text = "2.5"

    los_style = ET.SubElement(doc, "Style", {"id": "rlosRing"})
    lls = ET.SubElement(los_style, "LineStyle")
    ET.SubElement(lls, "color").text = "6622d3ee"
    ET.SubElement(lls, "width").text = "1.5"
    ps = ET.SubElement(los_style, "PolyStyle")
    ET.SubElement(ps, "color").text = "1422d3ee"

    # Folder 1: Planned Stations
    f_sites = ET.SubElement(doc, "Folder")
    ET.SubElement(f_sites, "name").text = "Planned DF Stations"
    for st in analysis["stations"]:
        pm = ET.SubElement(f_sites, "Placemark")
        ET.SubElement(pm, "name").text = f"{st['callsign']} ({st['station_id']})"
        ET.SubElement(pm, "styleUrl").text = "#plannedSite"
        ET.SubElement(pm, "description").text = (
            f"Mode: {st['mode'].upper()}\n"
            f"MGRS: {st['mgrs']}\n"
            f"Antenna Height: {st['antenna_height_m']} m\n"
            f"Radio Horizon (RLOS): {st['rlos_km']} km\n"
            f"UCA Spacing: {uca['adj_spacing_cm']} cm (Radius {uca['uca_radius_cm']} cm)"
        )
        pt = ET.SubElement(pm, "Point")
        ET.SubElement(pt, "coordinates").text = f"{st['lon']:.6f},{st['lat']:.6f},{st['antenna_height_m']:.1f}"

    # Folder 2: Baseline Geometry
    if len(plan.stations) >= 2:
        f_bl = ET.SubElement(doc, "Folder")
        ET.SubElement(f_bl, "name").text = "Station Baselines"
        for bl in analysis["baselines"]:
            a = next(s for s in plan.stations if s.station_id == bl["from_id"])
            b = next(s for s in plan.stations if s.station_id == bl["to_id"])
            pm = ET.SubElement(f_bl, "Placemark")
            ET.SubElement(pm, "name").text = f"{bl['from_callsign']} - {bl['to_callsign']} ({bl['distance_km']} km)"
            ET.SubElement(pm, "styleUrl").text = "#baselineLine"
            ln = ET.SubElement(pm, "LineString")
            ET.SubElement(ln, "tessellate").text = "1"
            ET.SubElement(ln, "coordinates").text = f"{a.lon:.6f},{a.lat:.6f},0 {b.lon:.6f},{b.lat:.6f},0"

    # Folder 3: Radio Horizon Rings
    f_los = ET.SubElement(doc, "Folder")
    ET.SubElement(f_los, "name").text = "Radio Horizon (RLOS) Coverage"
    for st in analysis["stations"]:
        pm = ET.SubElement(f_los, "Placemark")
        ET.SubElement(pm, "name").text = f"{st['callsign']} RLOS ({st['rlos_km']} km)"
        ET.SubElement(pm, "styleUrl").text = "#rlosRing"
        ring_pts = []
        for deg in range(0, 361, 12):
            lat_r, lon_r = destination_point(st["lat"], st["lon"], float(deg), st["rlos_km"] * 1000.0)
            ring_pts.append(f"{lon_r:.6f},{lat_r:.6f},0")
        poly = ET.SubElement(pm, "Polygon")
        ET.SubElement(poly, "tessellate").text = "1"
        ob = ET.SubElement(poly, "outerBoundaryIs")
        lr = ET.SubElement(ob, "LinearRing")
        ET.SubElement(lr, "coordinates").text = " ".join(ring_pts)

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="unicode")


def build_deployment_kmz(plan: DeploymentPlan) -> bytes:
    kml = build_deployment_kml(plan)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", kml.encode("utf-8"))
    return buf.getvalue()
