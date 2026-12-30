"""Multi-station bearing-only triangulation (Stansfield WLS + Angular MLE + Error Ellipse)."""

from __future__ import annotations

import math
from typing import Optional

import numpy as np
from scipy.optimize import least_squares

from kraken_df.fusion.geo import (
    enu_to_wgs84,
    wgs84_to_enu,
    wrap_angle_180,
    wrap_angle_360,
)
from kraken_df.models import (
    BearingReport,
    ErrorEllipse,
    FusionConfig,
    StationBearingUsed,
    TargetFix,
    classify_band,
)

# 95% confidence scaling factor for 2 degrees of freedom: chi2.ppf(0.95, df=2)
CHI2_95_2DOF = 5.991464547107979


def estimate_bearing_sigma_deg(confidence: float, power_db: float = -50.0) -> float:
    """Estimate 1-sigma angular uncertainty (degrees) from KrakenSDR confidence and power."""
    # KrakenSDR MUSIC confidence typically ranges ~1.0 (weak/broad) to >15.0 (sharp peak).
    conf = max(confidence, 0.25)
    sigma = 10.0 / math.sqrt(conf)
    if power_db < -80.0:
        sigma *= 1.3
    return float(np.clip(sigma, 1.5, 18.0))


def _pairwise_forward_intersections(
    positions: np.ndarray, bearings_rad: np.ndarray, max_range_m: float
) -> list[np.ndarray]:
    """Compute valid forward ray intersections for all station pairs."""
    n = len(positions)
    intersections: list[np.ndarray] = []
    for i in range(n):
        ui = np.array([math.sin(bearings_rad[i]), math.cos(bearings_rad[i])])
        for j in range(i + 1, n):
            uj = np.array([math.sin(bearings_rad[j]), math.cos(bearings_rad[j])])
            # Solve p_i + t_i * u_i = p_j + t_j * u_j
            mat = np.column_stack([ui, -uj])
            det = mat[0, 0] * mat[1, 1] - mat[0, 1] * mat[1, 0]
            if abs(det) < 0.05:  # Nearly parallel (< ~3 deg crossing)
                continue
            rhs = positions[j] - positions[i]
            t = np.linalg.solve(mat, rhs)
            if t[0] > 10.0 and t[1] > 10.0 and t[0] < max_range_m and t[1] < max_range_m:
                intersections.append(positions[i] + t[0] * ui)
    return intersections


def _stansfield_initial_guess(
    positions: np.ndarray, bearings_rad: np.ndarray, weights: np.ndarray, max_range_m: float
) -> Optional[np.ndarray]:
    """Compute initial ENU position estimate via weighted linear least squares or pairwise median."""
    # Prefer median of valid forward pairwise intersections if available (robust against behind-ray flips)
    pair_pts = _pairwise_forward_intersections(positions, bearings_rad, max_range_m)
    if pair_pts:
        return np.median(np.vstack(pair_pts), axis=0)

    # Fallback: linear normal-equation intersection
    normals = np.column_stack([np.cos(bearings_rad), -np.sin(bearings_rad)])
    rhs = np.sum(normals * positions, axis=1)
    w_sqrt = np.sqrt(weights)
    aw = normals * w_sqrt[:, None]
    bw = rhs * w_sqrt
    ata = aw.T @ aw
    if np.linalg.cond(ata) > 1e6:
        return None
    est = np.linalg.solve(ata, aw.T @ bw)
    if np.linalg.norm(est) > max_range_m:
        return None
    return est


def _solve_mle_subset(
    positions: np.ndarray,
    bearings_deg: np.ndarray,
    sigmas_deg: np.ndarray,
    max_range_m: float,
) -> Optional[tuple[np.ndarray, np.ndarray]]:
    """Solve nonlinear bearing-only MLE in ENU meters. Returns (xy_enu, residuals_deg)."""
    bearings_rad = np.radians(bearings_deg)
    weights = 1.0 / np.maximum(sigmas_deg**2, 1e-4)

    x0 = _stansfield_initial_guess(positions, bearings_rad, weights, max_range_m)
    if x0 is None:
        return None

    def residual_fn(xy: np.ndarray) -> np.ndarray:
        de = xy[0] - positions[:, 0]
        dn = xy[1] - positions[:, 1]
        pred_deg = np.degrees(np.arctan2(de, dn))
        diff = np.array([wrap_angle_180(p - b) for p, b in zip(pred_deg, bearings_deg)])
        return diff / sigmas_deg

    res = least_squares(
        residual_fn,
        x0=x0,
        method="lm",
        max_nfev=120,
    )
    xy = res.x
    if not np.all(np.isfinite(xy)):
        return None

    # Check max range from centroid
    if float(np.linalg.norm(xy)) > max_range_m:
        return None

    # Compute raw angular residuals
    de = xy[0] - positions[:, 0]
    dn = xy[1] - positions[:, 1]
    ranges = np.hypot(de, dn)
    if np.any(ranges < 5.0):
        # Emitter sits essentially on top of a station; still valid but avoid div-by-zero later
        pass
    pred_deg = np.degrees(np.arctan2(de, dn))
    raw_residuals = np.array([wrap_angle_180(p - b) for p, b in zip(pred_deg, bearings_deg)])

    # Ensure target is in front of all active rays (not behind > 90 deg)
    if np.any(np.abs(raw_residuals) > 85.0):
        return None

    return xy, raw_residuals


def _compute_error_ellipse_and_gdop(
    xy: np.ndarray,
    positions: np.ndarray,
    sigmas_deg: np.ndarray,
    residuals_deg: np.ndarray,
) -> tuple[ErrorEllipse, float]:
    """Compute 95% confidence error ellipse and GDOP from Fisher Information Matrix."""
    de = xy[0] - positions[:, 0]
    dn = xy[1] - positions[:, 1]
    r2 = np.maximum(de**2 + dn**2, 25.0)  # floor at 5m range to keep matrix finite

    # Jacobian of azimuth theta = atan2(de, dn) w.r.t [e, n]
    # d(atan2(e, n))/de = n / (e^2 + n^2), d(atan2(e, n))/dn = -e / (e^2 + n^2)
    jac = np.column_stack([dn / r2, -de / r2])  # radians per meter

    # Inflate sigma if observed residuals exceed nominal a-priori sigma
    rms_res_deg = float(np.sqrt(np.mean(residuals_deg**2))) if len(residuals_deg) > 0 else 0.0
    eff_sigmas_deg = np.maximum(sigmas_deg, rms_res_deg * 0.85)
    sigmas_rad = np.radians(eff_sigmas_deg)
    inv_var = 1.0 / np.maximum(sigmas_rad**2, 1e-8)

    fisher = jac.T @ (jac * inv_var[:, None])
    # Regularize slightly to guarantee invertibility on near-collinear geometry
    reg = np.eye(2) * 1e-12
    cov = np.linalg.inv(fisher + reg)

    eigvals, eigvecs = np.linalg.eigh(cov)
    # Sort descending so index 0 is major axis
    order = np.argsort(eigvals)[::-1]
    eigvals = np.maximum(eigvals[order], 1.0)
    eigvecs = eigvecs[:, order]

    semi_major = float(math.sqrt(CHI2_95_2DOF * eigvals[0]))
    semi_minor = float(math.sqrt(CHI2_95_2DOF * eigvals[1]))
    # Cap at 50 km for clean rendering in ATAK
    semi_major = min(semi_major, 50000.0)
    semi_minor = min(semi_minor, 50000.0)

    # Eigenvector in ENU [e, n] -> clockwise azimuth from True North
    major_vec = eigvecs[:, 0]
    angle_deg = wrap_angle_360(math.degrees(math.atan2(major_vec[0], major_vec[1]))) % 180.0

    # Conservative 95% circular error for ATAK CoT 'ce' attribute
    cep_m = round(max(10.0, 0.5 * (semi_major + semi_minor)), 1)

    # Dimensionless GDOP: compare sqrt(trace(cov)) against ideal orthogonal range * sigma
    mean_range = float(np.mean(np.sqrt(r2)))
    mean_sigma_rad = float(np.mean(sigmas_rad))
    ideal_pos_sigma = max(mean_range * mean_sigma_rad / math.sqrt(len(positions)), 1.0)
    actual_pos_sigma = math.sqrt(float(np.trace(cov)))
    gdop = float(np.clip(actual_pos_sigma / ideal_pos_sigma, 1.0, 99.0))

    ellipse = ErrorEllipse(
        semi_major_m=round(semi_major, 1),
        semi_minor_m=round(semi_minor, 1),
        angle_deg=round(angle_deg, 1),
        cep_m=cep_m,
    )
    return ellipse, round(gdop, 2)


def triangulate_bearings(
    reports: list[BearingReport],
    config: Optional[FusionConfig] = None,
) -> Optional[TargetFix]:
    """Triangulate an emitter location from 2 or more KrakenSDR BearingReports.

    Uses Stansfield WLS initialization followed by nonlinear angular MLE, with
    leave-one-out outlier rejection when 3+ stations participate.
    """
    cfg = config or FusionConfig()

    # Deduplicate by station_id (keep newest report per station)
    by_station: dict[str, BearingReport] = {}
    for rep in reports:
        if rep.confidence < cfg.min_confidence or rep.power_db < cfg.min_power_db:
            continue
        prev = by_station.get(rep.station_id)
        if prev is None or rep.timestamp >= prev.timestamp:
            by_station[rep.station_id] = rep

    active_reports = list(by_station.values())
    if len(active_reports) < cfg.min_stations:
        return None

    # Local ENU origin at centroid of stations
    ref_lat = float(np.mean([r.lat for r in active_reports]))
    ref_lon = float(np.mean([r.lon for r in active_reports]))
    max_range_m = cfg.max_range_km * 1000.0

    positions = np.array(
        [wgs84_to_enu(r.lat, r.lon, ref_lat, ref_lon) for r in active_reports],
        dtype=float,
    )
    bearings_deg = np.array([wrap_angle_360(r.true_bearing_deg) for r in active_reports], dtype=float)
    sigmas_deg = np.array(
        [estimate_bearing_sigma_deg(r.confidence, r.power_db) for r in active_reports],
        dtype=float,
    )

    # Ensure stations aren't all co-located (< 20 m baseline)
    max_baseline = 0.0
    for i in range(len(positions)):
        for j in range(i + 1, len(positions)):
            d = float(np.linalg.norm(positions[i] - positions[j]))
            if d > max_baseline:
                max_baseline = d
    if max_baseline < 20.0:
        return None

    rejected_indices: set[int] = set()
    solved = _solve_mle_subset(positions, bearings_deg, sigmas_deg, max_range_m)

    # If 3+ stations and either failed or worst residual exceeds threshold, try leave-one-out
    if len(active_reports) >= 3:
        need_loo = solved is None or float(np.max(np.abs(solved[1]))) > cfg.max_residual_deg
        if need_loo:
            best_score = float("inf")
            best_solution: Optional[tuple[np.ndarray, np.ndarray, int]] = None
            for drop_idx in range(len(active_reports)):
                keep = [i for i in range(len(active_reports)) if i != drop_idx]
                if len(keep) < cfg.min_stations:
                    continue
                sub = _solve_mle_subset(
                    positions[keep], bearings_deg[keep], sigmas_deg[keep], max_range_m
                )
                if sub is None:
                    continue
                sub_xy, sub_res = sub
                rms = float(np.sqrt(np.mean(sub_res**2)))
                if rms >= cfg.max_residual_deg:
                    continue
                _, sub_gdop = _compute_error_ellipse_and_gdop(
                    sub_xy, positions[keep], sigmas_deg[keep], sub_res
                )
                mean_sigma = float(np.mean(sigmas_deg[keep]))
                # For >=4 stations, RMS dominates; for 3->2 stations (where RMS ~ 0),
                # MUSIC confidence (lower sigma) and intersection geometry (lower GDOP) break ties cleanly.
                score = rms * 2.0 + mean_sigma + 0.5 * min(sub_gdop, 10.0)
                if score < best_score:
                    best_score = score
                    best_solution = (sub_xy, sub_res, drop_idx, rms)

            if best_solution is not None:
                sub_xy, _, drop_idx, sub_rms = best_solution
                # Accept LOO if original failed or LOO substantially improves RMS
                orig_rms = (
                    float(np.sqrt(np.mean(solved[1] ** 2))) if solved is not None else float("inf")
                )
                if solved is None or (sub_rms < orig_rms * 0.6 and sub_rms < cfg.max_residual_deg):
                    rejected_indices.add(drop_idx)
                    # Recompute residuals against all stations for reporting
                    de = sub_xy[0] - positions[:, 0]
                    dn = sub_xy[1] - positions[:, 1]
                    pred_deg = np.degrees(np.arctan2(de, dn))
                    all_res = np.array(
                        [wrap_angle_180(p - b) for p, b in zip(pred_deg, bearings_deg)]
                    )
                    solved = (sub_xy, all_res)

    if solved is None:
        return None

    xy, all_residuals = solved
    keep_indices = [i for i in range(len(active_reports)) if i not in rejected_indices]
    if len(keep_indices) < cfg.min_stations:
        return None

    kept_residuals = all_residuals[keep_indices]
    rms_residual = float(np.sqrt(np.mean(kept_residuals**2)))
    if rms_residual > cfg.max_residual_deg * 1.5:
        return None

    ellipse, gdop = _compute_error_ellipse_and_gdop(
        xy, positions[keep_indices], sigmas_deg[keep_indices], kept_residuals
    )
    target_lat, target_lon = enu_to_wgs84(float(xy[0]), float(xy[1]), ref_lat, ref_lon)

    weights = 1.0 / np.maximum(sigmas_deg**2, 1e-4)
    total_w = float(np.sum(weights[keep_indices])) or 1.0

    used_bearings: list[StationBearingUsed] = []
    for idx, rep in enumerate(active_reports):
        is_rej = idx in rejected_indices
        used_bearings.append(
            StationBearingUsed(
                station_id=rep.station_id,
                callsign=rep.callsign or rep.station_id.upper(),
                lat=rep.lat,
                lon=rep.lon,
                true_bearing_deg=round(wrap_angle_360(rep.true_bearing_deg), 2),
                confidence=round(rep.confidence, 2),
                power_db=round(rep.power_db, 1),
                residual_deg=round(float(all_residuals[idx]), 2),
                weight=0.0 if is_rej else round(float(weights[idx] / total_w), 3),
                rejected=is_rej,
            )
        )

    kept_reports = [active_reports[i] for i in keep_indices]
    avg_freq = float(np.mean([r.freq_mhz for r in kept_reports]))
    avg_conf = float(np.mean([r.confidence for r in kept_reports]))
    max_pwr = float(np.max([r.power_db for r in kept_reports]))
    newest_ts = max(r.timestamp for r in kept_reports)

    return TargetFix(
        timestamp=newest_ts,
        freq_mhz=round(avg_freq, 4),
        band=classify_band(avg_freq),
        lat=round(target_lat, 6),
        lon=round(target_lon, 6),
        alt_m=0.0,
        ellipse=ellipse,
        gdop=gdop,
        rms_residual_deg=round(rms_residual, 2),
        avg_confidence=round(avg_conf, 2),
        max_power_db=round(max_pwr, 1),
        num_stations=len(keep_indices),
        bearings=used_bearings,
    )
