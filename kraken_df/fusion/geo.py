"""WGS84 geodesic and local East-North-Up (ENU) coordinate utilities."""

from __future__ import annotations

import math

WGS84_A = 6378137.0  # Semi-major axis (m)
WGS84_F = 1.0 / 298.257223563  # Flattening
WGS84_E2 = 2.0 * WGS84_F - WGS84_F * WGS84_F
EARTH_MEAN_RADIUS_M = 6371008.8


def wrap_angle_360(deg: float) -> float:
    """Wrap angle in degrees to [0, 360)."""
    return deg % 360.0


def wrap_angle_180(deg: float) -> float:
    """Wrap angle difference in degrees to [-180, 180)."""
    return (deg + 180.0) % 360.0 - 180.0


def _wgs84_radii(lat_deg: float) -> tuple[float, float]:
    """Return meridional (M) and prime vertical (N) radii of curvature at latitude."""
    phi = math.radians(lat_deg)
    sin_phi = math.sin(phi)
    denom = math.sqrt(1.0 - WGS84_E2 * sin_phi * sin_phi)
    n_radius = WGS84_A / denom
    m_radius = WGS84_A * (1.0 - WGS84_E2) / (denom**3)
    return m_radius, n_radius


def wgs84_to_enu(
    lat: float, lon: float, ref_lat: float, ref_lon: float
) -> tuple[float, float]:
    """Convert WGS84 (lat, lon) to local East-North (meters) relative to reference origin."""
    m_radius, n_radius = _wgs84_radii(ref_lat)
    d_lat = math.radians(lat - ref_lat)
    d_lon = math.radians(lon - ref_lon)
    east_m = d_lon * n_radius * math.cos(math.radians(ref_lat))
    north_m = d_lat * m_radius
    return east_m, north_m


def enu_to_wgs84(
    east_m: float, north_m: float, ref_lat: float, ref_lon: float
) -> tuple[float, float]:
    """Convert local East-North (meters) back to WGS84 (lat, lon)."""
    m_radius, n_radius = _wgs84_radii(ref_lat)
    d_lat = north_m / m_radius
    cos_ref = math.cos(math.radians(ref_lat))
    d_lon = east_m / (n_radius * max(abs(cos_ref), 1e-9))
    lat = ref_lat + math.degrees(d_lat)
    lon = ref_lon + math.degrees(d_lon)
    return lat, lon


def haversine_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Great-circle distance between two WGS84 points in meters."""
    phi1, phi2 = math.radians(lat1), math.radians(lat2)
    d_phi = math.radians(lat2 - lat1)
    d_lam = math.radians(lon2 - lon1)
    a = (
        math.sin(d_phi / 2.0) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(d_lam / 2.0) ** 2
    )
    return 2.0 * EARTH_MEAN_RADIUS_M * math.atan2(math.sqrt(a), math.sqrt(max(1.0 - a, 0.0)))


def initial_bearing_deg(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    """Forward azimuth (degrees clockwise from True North) from point 1 to point 2 on WGS84."""
    mid_lat = 0.5 * (lat1 + lat2)
    east_m, north_m = wgs84_to_enu(lat2, lon2, lat1, lon1)
    # Refine slightly with midpoint curvature for distances > 20 km
    m_radius, n_radius = _wgs84_radii(mid_lat)
    east_mid = math.radians(lon2 - lon1) * n_radius * math.cos(math.radians(mid_lat))
    north_mid = math.radians(lat2 - lat1) * m_radius
    if abs(east_mid) + abs(north_mid) > 0:
        east_m, north_m = east_mid, north_mid
    return wrap_angle_360(math.degrees(math.atan2(east_m, north_m)))


def destination_point(
    lat: float, lon: float, bearing_deg: float, distance_m: float
) -> tuple[float, float]:
    """Destination WGS84 (lat, lon) starting at (lat, lon) moving along bearing for distance_m."""
    phi1 = math.radians(lat)
    lam1 = math.radians(lon)
    theta = math.radians(bearing_deg)
    delta = distance_m / EARTH_MEAN_RADIUS_M

    sin_phi2 = math.sin(phi1) * math.cos(delta) + math.cos(phi1) * math.sin(delta) * math.cos(theta)
    phi2 = math.asin(max(-1.0, min(1.0, sin_phi2)))
    y = math.sin(theta) * math.sin(delta) * math.cos(phi1)
    x = math.cos(delta) - math.sin(phi1) * math.sin(phi2)
    lam2 = lam1 + math.atan2(y, x)
    return math.degrees(phi2), ((math.degrees(lam2) + 540.0) % 360.0) - 180.0


def ellipse_polygon_wgs84(
    center_lat: float,
    center_lon: float,
    semi_major_m: float,
    semi_minor_m: float,
    angle_deg: float,
    num_points: int = 24,
) -> list[tuple[float, float]]:
    """Generate closed WGS84 polygon vertices approximating an uncertainty ellipse."""
    # angle_deg is clockwise from True North (azimuth of semi-major axis)
    az_rad = math.radians(angle_deg)
    sin_az = math.sin(az_rad)
    cos_az = math.cos(az_rad)

    pts: list[tuple[float, float]] = []
    for i in range(num_points):
        t = 2.0 * math.pi * i / num_points
        # Major axis along u = (sin_az, cos_az), minor axis along v = (cos_az, -sin_az)
        major_comp = semi_major_m * math.cos(t)
        minor_comp = semi_minor_m * math.sin(t)
        east_m = major_comp * sin_az + minor_comp * cos_az
        north_m = major_comp * cos_az - minor_comp * sin_az
        pts.append(enu_to_wgs84(east_m, north_m, center_lat, center_lon))
    pts.append(pts[0])
    return pts
