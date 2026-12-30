"""Standards-compliant ATAK Cursor-on-Target (CoT 2.0) XML builders."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from xml.etree import ElementTree as ET

from kraken_df.fusion.geo import destination_point, ellipse_polygon_wgs84
from kraken_df.models import AtakTransportConfig, StationStatus, TargetTrack


def format_cot_time(dt: datetime) -> str:
    """Format datetime as ISO-8601 UTC timestamp expected by ATAK."""
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def argb_to_signed_int(alpha: int, red: int, green: int, blue: int) -> int:
    """Convert 8-bit ARGB channels to signed 32-bit integer used by ATAK drawing CoT."""
    unsigned = ((alpha & 0xFF) << 24) | ((red & 0xFF) << 16) | ((green & 0xFF) << 8) | (blue & 0xFF)
    if unsigned >= 0x80000000:
        return unsigned - 0x100000000
    return unsigned


def _serialize_event(event: ET.Element) -> str:
    return ET.tostring(event, encoding="unicode", xml_declaration=False)


def build_station_cot(
    station: StationStatus,
    config: AtakTransportConfig,
    now: datetime | None = None,
) -> str:
    """Build CoT XML for a KrakenSDR DF station (Fixed or Mobile)."""
    ts = now or datetime.now(timezone.utc)
    stale = ts + timedelta(seconds=config.station_stale_sec)

    event = ET.Element(
        "event",
        {
            "version": "2.0",
            "uid": f"KRAKEN-DF-STATION-{station.station_id}",
            "type": config.station_cot_type,
            "how": "m-g" if station.mode.value == "mobile" else "h-e",
            "time": format_cot_time(ts),
            "start": format_cot_time(ts),
            "stale": format_cot_time(stale),
        },
    )
    ET.SubElement(
        event,
        "point",
        {
            "lat": f"{station.lat:.6f}",
            "lon": f"{station.lon:.6f}",
            "hae": f"{station.alt_m:.1f}",
            "ce": "15.0",
            "le": "30.0",
        },
    )
    detail = ET.SubElement(event, "detail")
    ET.SubElement(detail, "contact", {"callsign": station.callsign})
    ET.SubElement(
        detail,
        "track",
        {
            "course": f"{station.heading_deg:.1f}",
            "speed": f"{station.speed_mps:.2f}",
        },
    )
    ET.SubElement(
        detail,
        "precisionlocation",
        {
            "geopointsrc": "GPS" if station.mode.value == "mobile" else "USER",
            "altsrc": "GPS" if station.mode.value == "mobile" else "USER",
        },
    )
    bearing_str = (
        f"{station.last_bearing_deg:.1f} deg" if station.last_bearing_deg is not None else "N/A"
    )
    conf_str = f"{station.last_confidence:.1f}" if station.last_confidence is not None else "N/A"
    pwr_str = f"{station.last_power_db:.1f} dB" if station.last_power_db is not None else "N/A"

    offset_str = (
        f"{station.clock_offset_ms:+.0f} ms" if station.clock_offset_ms is not None else "N/A"
    )
    comp_str = " [AUTO-COMP]" if station.clock_compensated else ""
    remarks = ET.SubElement(detail, "remarks")
    remarks.text = (
        f"KrakenSDR DF Station ({station.mode.value.upper()})\n"
        f"Freq: {station.freq_mhz:.4f} MHz | UCA Spacing: {station.ant_spacing_m:.3f} m\n"
        f"Last Bearing: {bearing_str} | Conf: {conf_str} | Power: {pwr_str}\n"
        f"TimeSync: {station.time_source} ({offset_str}{comp_str}) | GPS: {'LOCK' if station.gps_fix else 'NO FIX'}"
    )
    return _serialize_event(event)


def build_lob_cot(
    station: StationStatus,
    config: AtakTransportConfig,
    now: datetime | None = None,
    rejected: bool = False,
) -> str | None:
    """Build ATAK polyline CoT (u-d-f) representing a Line of Bearing from a DF station."""
    if station.last_bearing_deg is None:
        return None

    ts = now or datetime.now(timezone.utc)
    stale = ts + timedelta(seconds=min(config.target_stale_sec, 30))

    end_lat, end_lon = destination_point(
        station.lat,
        station.lon,
        station.last_bearing_deg,
        config.lob_length_km * 1000.0,
    )

    event = ET.Element(
        "event",
        {
            "version": "2.0",
            "uid": f"KRAKEN-DF-LOB-{station.station_id}",
            "type": "u-d-f",
            "how": "h-e",
            "time": format_cot_time(ts),
            "start": format_cot_time(ts),
            "stale": format_cot_time(stale),
        },
    )
    ET.SubElement(
        event,
        "point",
        {
            "lat": f"{station.lat:.6f}",
            "lon": f"{station.lon:.6f}",
            "hae": "0.0",
            "ce": "9999999.0",
            "le": "9999999.0",
        },
    )
    detail = ET.SubElement(event, "detail")
    ET.SubElement(
        detail,
        "contact",
        {"callsign": f"LOB {station.callsign} ({station.last_bearing_deg:.0f} deg)"},
    )
    ET.SubElement(detail, "link", {"point": f"{station.lat:.6f},{station.lon:.6f}"})
    ET.SubElement(detail, "link", {"point": f"{end_lat:.6f},{end_lon:.6f}"})

    # Color by confidence/rejection: cyan/amber for normal, muted gray-red if rejected outlier
    if rejected:
        stroke = argb_to_signed_int(140, 239, 68, 68)
    elif (station.last_confidence or 0.0) >= 6.0:
        stroke = argb_to_signed_int(220, 34, 211, 238)  # Bright Cyan
    else:
        stroke = argb_to_signed_int(180, 250, 204, 21)  # Amber

    ET.SubElement(detail, "strokeColor", {"value": str(stroke)})
    ET.SubElement(detail, "strokeWeight", {"value": "2.5"})
    ET.SubElement(detail, "strokeStyle", {"value": "dashed" if rejected else "solid"})
    ET.SubElement(detail, "labels_on", {"value": "false"})
    remarks = ET.SubElement(detail, "remarks")
    remarks.text = (
        f"LOB from {station.callsign}: {station.last_bearing_deg:.1f} deg True | "
        f"Freq {station.freq_mhz:.4f} MHz | Conf {station.last_confidence or 0.0:.1f}"
    )
    return _serialize_event(event)


def build_target_cot(
    track: TargetTrack,
    config: AtakTransportConfig,
    now: datetime | None = None,
) -> str:
    """Build CoT XML for a triangulated RF emitter target (with Kalman velocity vector & MGRS)."""
    ts = now or datetime.now(timezone.utc)
    stale = ts + timedelta(seconds=config.target_stale_sec)
    cot_type = track.cot_type_override or config.target_cot_type

    event = ET.Element(
        "event",
        {
            "version": "2.0",
            "uid": f"KRAKEN-DF-TARGET-{track.track_id}",
            "type": cot_type,
            "how": "m-g",
            "time": format_cot_time(ts),
            "start": format_cot_time(ts),
            "stale": format_cot_time(stale),
        },
    )
    ET.SubElement(
        event,
        "point",
        {
            "lat": f"{track.lat:.6f}",
            "lon": f"{track.lon:.6f}",
            "hae": f"{track.alt_m:.1f}",
            "ce": f"{track.ellipse.cep_m:.1f}",
            "le": "9999999.0",
        },
    )
    detail = ET.SubElement(event, "detail")
    ET.SubElement(detail, "contact", {"callsign": track.callsign})
    if track.speed_mps >= 0.8:
        ET.SubElement(
            detail,
            "track",
            {
                "course": f"{track.course_deg:.1f}",
                "speed": f"{track.speed_mps:.2f}",
            },
        )
    ET.SubElement(
        detail,
        "precisionlocation",
        {"geopointsrc": "CALC", "altsrc": "DTED0"},
    )
    stations_str = ", ".join(
        f"{b.callsign}({b.true_bearing_deg:.0f}deg{'*REJ' if b.rejected else ''})"
        for b in track.bearings
    )
    vel_line = (
        f"Velocity: {track.speed_mps * 3.6:.1f} km/h @ {track.course_deg:.0f} deg\n"
        if track.speed_mps >= 0.8
        else ""
    )
    mgrs_line = f"MGRS: {track.mgrs}\n" if track.mgrs else ""
    alert_line = f"ALERTS: {', '.join(track.alert_tags)}\n" if track.alert_tags else ""
    remarks = ET.SubElement(detail, "remarks")
    remarks.text = (
        f"RF Emitter [{track.band.value}] {track.freq_mhz:.4f} MHz\n"
        f"{alert_line}"
        f"{mgrs_line}"
        f"{vel_line}"
        f"State: {track.state.value.upper()} | Hits: {track.hit_count} | Stations: {track.num_stations}\n"
        f"95% CEP: {track.ellipse.cep_m:.0f} m | Ellipse: {track.ellipse.semi_major_m:.0f}x{track.ellipse.semi_minor_m:.0f} m @ {track.ellipse.angle_deg:.0f} deg\n"
        f"GDOP: {track.gdop:.2f} | RMS Residual: {track.rms_residual_deg:.1f} deg | Max Power: {track.max_power_db:.1f} dB\n"
        f"LOBs: {stations_str}"
    )
    return _serialize_event(event)


def build_error_ellipse_cot(
    track: TargetTrack,
    config: AtakTransportConfig,
    now: datetime | None = None,
) -> str:
    """Build closed polygon CoT (u-d-f) visualizing the 95% confidence uncertainty ellipse in ATAK."""
    ts = now or datetime.now(timezone.utc)
    stale = ts + timedelta(seconds=config.target_stale_sec)

    vertices = ellipse_polygon_wgs84(
        track.lat,
        track.lon,
        max(track.ellipse.semi_major_m, 15.0),
        max(track.ellipse.semi_minor_m, 15.0),
        track.ellipse.angle_deg,
        num_points=24,
    )

    event = ET.Element(
        "event",
        {
            "version": "2.0",
            "uid": f"KRAKEN-DF-ELLIPSE-{track.track_id}",
            "type": "u-d-f",
            "how": "h-e",
            "time": format_cot_time(ts),
            "start": format_cot_time(ts),
            "stale": format_cot_time(stale),
        },
    )
    ET.SubElement(
        event,
        "point",
        {
            "lat": f"{track.lat:.6f}",
            "lon": f"{track.lon:.6f}",
            "hae": "0.0",
            "ce": f"{track.ellipse.cep_m:.1f}",
            "le": "9999999.0",
        },
    )
    detail = ET.SubElement(event, "detail")
    ET.SubElement(detail, "contact", {"callsign": f"{track.callsign} 95% CEP"})
    for v_lat, v_lon in vertices:
        ET.SubElement(detail, "link", {"point": f"{v_lat:.6f},{v_lon:.6f}"})

    stroke = argb_to_signed_int(210, 249, 115, 22)  # Tactical Orange
    fill = argb_to_signed_int(55, 249, 115, 22)     # Translucent Orange
    ET.SubElement(detail, "strokeColor", {"value": str(stroke)})
    ET.SubElement(detail, "fillColor", {"value": str(fill)})
    ET.SubElement(detail, "strokeWeight", {"value": "2.0"})
    ET.SubElement(detail, "labels_on", {"value": "false"})
    return _serialize_event(event)
