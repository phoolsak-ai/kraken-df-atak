"""Vectorized 2D Angular Likelihood Heatmap for multi-station RF Direction Finding."""

from __future__ import annotations

import math
from typing import Any, Optional

import numpy as np

from kraken_df.fusion.geo import enu_to_wgs84, wgs84_to_enu
from kraken_df.fusion.triangulator import estimate_bearing_sigma_deg
from kraken_df.models import BearingReport


def compute_likelihood_heatmap(
    reports: list[BearingReport],
    grid_size: int = 34,
    span_km: Optional[float] = None,
    min_intensity: float = 0.18,
    center_hint: Optional[tuple[float, float]] = None,
) -> dict[str, Any]:
    """Compute a normalized 2D bearing-likelihood heatmap in local ENU coordinates.

    For each grid cell (e, n), sums confidence-weighted angular Gaussian likelihoods
    across all participating stations (using joint product/sum blend so intersecting rays
    shine bright red/orange while individual rays remain faintly visible).
    """
    if len(reports) < 2:
        return {
            "grid_size": grid_size,
            "num_stations": len(reports),
            "cell_radius_m": 0.0,
            "peak": None,
            "points": [],
        }

    # Deduplicate newest report per station
    by_st: dict[str, BearingReport] = {}
    for r in reports:
        prev = by_st.get(r.station_id)
        if prev is None or r.timestamp >= prev.timestamp:
            by_st[r.station_id] = r
    active = list(by_st.values())
    if len(active) < 2:
        return {
            "grid_size": grid_size,
            "num_stations": len(active),
            "cell_radius_m": 0.0,
            "peak": None,
            "points": [],
        }

    if center_hint is not None:
        ref_lat, ref_lon = center_hint
    else:
        ref_lat = float(np.mean([r.lat for r in active]))
        ref_lon = float(np.mean([r.lon for r in active]))

    positions = np.array(
        [wgs84_to_enu(r.lat, r.lon, ref_lat, ref_lon) for r in active], dtype=float
    )
    bearings_deg = np.array([r.true_bearing_deg % 360.0 for r in active], dtype=float)
    sigmas_deg = np.array(
        [max(estimate_bearing_sigma_deg(r.confidence, r.power_db) * 1.4, 4.0) for r in active],
        dtype=float,
    )
    weights = 1.0 / np.maximum(sigmas_deg, 1.0)
    weights = weights / float(np.sum(weights))

    # Determine spatial extent covering all stations + margin
    if span_km is not None and span_km > 0:
        half_span_m = span_km * 500.0
    else:
        max_dist = float(np.max(np.hypot(positions[:, 0], positions[:, 1])))
        half_span_m = max(3500.0, min(35000.0, max_dist * 1.9))

    grid_size = max(12, min(60, grid_size))
    xs = np.linspace(-half_span_m, half_span_m, grid_size)
    ys = np.linspace(-half_span_m, half_span_m, grid_size)
    ee, nn = np.meshgrid(xs, ys)

    # Evaluate likelihood across stations
    sum_score = np.zeros_like(ee, dtype=float)
    log_prod = np.zeros_like(ee, dtype=float)

    for i in range(len(active)):
        de = ee - positions[i, 0]
        dn = nn - positions[i, 1]
        dist = np.hypot(de, dn)
        pred_deg = np.degrees(np.arctan2(de, dn))
        # Wrap angular error to [-180, 180]
        diff = (pred_deg - bearings_deg[i] + 180.0) % 360.0 - 180.0
        # Gaussian angular likelihood; attenuate right on top of station (< 80m)
        sigma = sigmas_deg[i]
        gauss = np.exp(-0.5 * (diff / sigma) ** 2)
        near_mask = np.clip(dist / 120.0, 0.2, 1.0)
        contrib = gauss * near_mask
        sum_score += weights[i] * contrib
        log_prod += weights[i] * np.log(np.maximum(contrib, 1e-4))

    # Blend additive ray visibility (35%) + multiplicative intersection sharpness (65%)
    joint = np.exp(log_prod)
    heat = 0.65 * joint + 0.35 * sum_score

    max_val = float(np.max(heat))
    if max_val <= 1e-6:
        return {
            "grid_size": grid_size,
            "num_stations": len(active),
            "cell_radius_m": round((2.0 * half_span_m) / grid_size, 1),
            "peak": None,
            "points": [],
        }

    norm = heat / max_val
    peak_idx = np.unravel_index(int(np.argmax(norm)), norm.shape)
    peak_lat, peak_lon = enu_to_wgs84(float(ee[peak_idx]), float(nn[peak_idx]), ref_lat, ref_lon)

    cell_step_m = (2.0 * half_span_m) / max(grid_size - 1, 1)
    cell_radius_m = round(cell_step_m * 0.72, 1)

    points: list[list[float]] = []
    mask = norm >= min_intensity
    ys_idx, xs_idx = np.where(mask)
    for r_i, c_i in zip(ys_idx, xs_idx):
        lat, lon = enu_to_wgs84(float(ee[r_i, c_i]), float(nn[r_i, c_i]), ref_lat, ref_lon)
        points.append([round(lat, 5), round(lon, 5), round(float(norm[r_i, c_i]), 3)])

    return {
        "grid_size": grid_size,
        "num_stations": len(active),
        "cell_radius_m": cell_radius_m,
        "peak": {"lat": round(peak_lat, 6), "lon": round(peak_lon, 6), "intensity": 1.0},
        "points": points,
    }
