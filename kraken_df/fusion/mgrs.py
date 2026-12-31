"""Pure-Python WGS84 <-> UTM -> MGRS (Military Grid Reference System) converter.

Zero external C dependencies. Covers standard latitude range 80S to 84N (including all of Thailand:
zones 47N, 47P, 47Q, 48P, 48Q).
"""

from __future__ import annotations

import math

WGS84_A = 6378137.0
WGS84_F = 1.0 / 298.257223563
WGS84_E2 = 2.0 * WGS84_F - WGS84_F * WGS84_F
WGS84_EP2 = WGS84_E2 / (1.0 - WGS84_E2)
UTM_K0 = 0.9996

LAT_BANDS = "CDEFGHJKLMNPQRSTUVWX"
SET1_COL_LETTERS = "ABCDEFGH"
SET2_COL_LETTERS = "JKLMNPQR"
SET3_COL_LETTERS = "STUVWXYZ"
ROW_LETTERS = "ABCDEFGHJKLMNPQRSTUV"  # 20 letters (I and O omitted)


def _utm_zone(lat: float, lon: float) -> int:
    zone = int(math.floor((lon + 180.0) / 6.0)) + 1
    # Standard Norway / Svalbard exceptions
    if 56.0 <= lat < 64.0 and 3.0 <= lon < 12.0:
        zone = 32
    elif 72.0 <= lat < 84.0:
        if 0.0 <= lon < 9.0:
            zone = 31
        elif 9.0 <= lon < 21.0:
            zone = 33
        elif 21.0 <= lon < 33.0:
            zone = 35
        elif 33.0 <= lon < 42.0:
            zone = 37
    return max(1, min(60, zone))


def _lat_band(lat: float) -> str:
    if lat < -80.0 or lat > 84.0:
        return "Z"
    idx = int(math.floor((lat + 80.0) / 8.0))
    idx = max(0, min(len(LAT_BANDS) - 1, idx))
    return LAT_BANDS[idx]


def wgs84_to_utm(lat: float, lon: float) -> tuple[int, str, float, float]:
    """Convert WGS84 (lat, lon) to (zone_number, band_letter, easting_m, northing_m)."""
    zone = _utm_zone(lat, lon)
    band = _lat_band(lat)

    phi = math.radians(lat)
    lam = math.radians(lon)
    lon0_deg = (zone - 1) * 6.0 - 180.0 + 3.0
    lam0 = math.radians(lon0_deg)

    sin_phi = math.sin(phi)
    cos_phi = math.cos(phi)
    tan_phi = math.tan(phi)

    n = WGS84_A / math.sqrt(1.0 - WGS84_E2 * sin_phi * sin_phi)
    t = tan_phi * tan_phi
    c = WGS84_EP2 * cos_phi * cos_phi
    a_coef = cos_phi * (lam - lam0)

    e2 = WGS84_E2
    e4 = e2 * e2
    e6 = e4 * e2
    m = WGS84_A * (
        (1.0 - e2 / 4.0 - 3.0 * e4 / 64.0 - 5.0 * e6 / 256.0) * phi
        - (3.0 * e2 / 8.0 + 3.0 * e4 / 32.0 + 45.0 * e6 / 1024.0) * math.sin(2.0 * phi)
        + (15.0 * e4 / 256.0 + 45.0 * e6 / 1024.0) * math.sin(4.0 * phi)
        - (35.0 * e6 / 3072.0) * math.sin(6.0 * phi)
    )

    easting = 500000.0 + UTM_K0 * n * (
        a_coef
        + (1.0 - t + c) * (a_coef**3) / 6.0
        + (5.0 - 18.0 * t + t * t + 72.0 * c - 58.0 * WGS84_EP2) * (a_coef**5) / 120.0
    )
    northing = UTM_K0 * (
        m
        + n
        * tan_phi
        * (
            (a_coef**2) / 2.0
            + (5.0 - t + 9.0 * c + 4.0 * c * c) * (a_coef**4) / 24.0
            + (61.0 - 58.0 * t + t * t + 600.0 * c - 330.0 * WGS84_EP2) * (a_coef**6) / 720.0
        )
    )
    if lat < 0.0:
        northing += 10000000.0

    return zone, band, easting, northing


def wgs84_to_mgrs(lat: float, lon: float, precision: int = 5, spaced: bool = True) -> str:
    """Convert WGS84 (lat, lon) to MGRS string (precision 5 = 1 m, 4 = 10 m, 3 = 100 m)."""
    if lat < -80.0 or lat > 84.0:
        return f"{lat:.5f},{lon:.5f}"

    precision = max(1, min(5, precision))
    zone, band, easting, northing = wgs84_to_utm(lat, lon)

    # Use floored integer meters consistently so 100 km square letter and remainder never disagree at boundaries
    e_int = max(100000, int(math.floor(easting)))
    n_int = max(0, int(math.floor(northing)))

    # 100 km column letter (sets repeat every 3 UTM zones)
    set_mod = (zone - 1) % 3
    col_set = (SET1_COL_LETTERS, SET2_COL_LETTERS, SET3_COL_LETTERS)[set_mod]
    col_idx = (e_int // 100000) - 1
    col_idx = max(0, min(len(col_set) - 1, col_idx))
    col_letter = col_set[col_idx]

    # 100 km row letter (even zones offset by +5 letters)
    row_offset = 5 if (zone % 2 == 0) else 0
    row_idx = ((n_int // 100000) + row_offset) % 20
    row_letter = ROW_LETTERS[row_idx]

    e_rem = e_int % 100000
    n_rem = n_int % 100000
    div = 10 ** (5 - precision)
    e_str = f"{e_rem // div:0{precision}d}"
    n_str = f"{n_rem // div:0{precision}d}"

    if spaced:
        return f"{zone}{band} {col_letter}{row_letter} {e_str} {n_str}"
    return f"{zone}{band}{col_letter}{row_letter}{e_str}{n_str}"
