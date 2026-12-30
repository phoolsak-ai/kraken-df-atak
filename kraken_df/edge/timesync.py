"""GPS/Chrony local time-sync inspection and NTP-style 4-timestamp clock offset utilities."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from typing import Optional

from kraken_df.models import TimeSyncQuality


@dataclass
class LocalTimeSyncStatus:
    time_source: str = "LOCAL"  # "GPS+PPS", "GPS", "NTP", "LOCAL"
    chrony_offset_ms: Optional[float] = None
    stratum: Optional[int] = None


def compute_ntp_offset_rtt_ms(
    t1_ms: float,
    t2_ms: float,
    t3_ms: float,
    t4_ms: float,
) -> tuple[float, float]:
    """Compute (clock_offset_ms, rtt_ms) from a 4-timestamp NTP exchange.

    Timestamps:
      t1_ms: station send time (station clock)
      t2_ms: server receive time (server clock)
      t3_ms: server reply send time (server clock)
      t4_ms: station receive time (station clock)

    Sign convention:
      clock_offset_ms = station_clock - server_clock
      (+5000 ms means station is 5 seconds ahead of server; subtract clock_offset_ms
       from a station timestamp to normalize it to server UTC.)
    """
    rtt_ms = max(0.0, (t4_ms - t1_ms) - (t3_ms - t2_ms))
    offset_ms = ((t1_ms - t2_ms) + (t4_ms - t3_ms)) / 2.0
    return round(offset_ms, 2), round(rtt_ms, 2)


def classify_time_sync(
    offset_ms: Optional[float],
    warn_ms: float = 250.0,
    compensate_ms: float = 1000.0,
) -> TimeSyncQuality:
    if offset_ms is None:
        return TimeSyncQuality.UNKNOWN
    abs_off = abs(offset_ms)
    if abs_off < warn_ms:
        return TimeSyncQuality.LOCKED
    if abs_off < compensate_ms:
        return TimeSyncQuality.DEGRADED
    return TimeSyncQuality.DRIFTED


def parse_chrony_sources(csv_text: str) -> str:
    """Parse `chronyc -c sources` CSV output to identify active time reference source.

    chronyc -c sources columns:
      0: mode ('#' refclock, '^' server, '=' peer)
      1: state ('*' current best, '+' combined, '-' not combined, '?' unreachable, 'x' falseticker)
      2: name/IP (e.g., 'PPS', 'GPS', 'NMEA', '100.64.0.1', 'th.pool.ntp.org')
    """
    selected_refclock: Optional[str] = None
    selected_server = False
    has_gps = False
    has_pps = False

    for line in csv_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 3:
            continue
        mode, state, name = parts[0], parts[1], parts[2].upper()
        if mode == "#" and state in {"*", "+"}:
            if "PPS" in name:
                has_pps = True
            if "GPS" in name or "NMEA" in name or "SHM" in name:
                has_gps = True
            if state == "*":
                selected_refclock = name
        elif mode in {"^", "="} and state == "*":
            selected_server = True

    if has_pps or (selected_refclock and "PPS" in selected_refclock):
        return "GPS+PPS"
    if has_gps or (selected_refclock and ("GPS" in selected_refclock or "NMEA" in selected_refclock)):
        return "GPS"
    if selected_server:
        return "NTP"
    return "LOCAL"


def parse_chrony_tracking(csv_text: str) -> tuple[Optional[float], Optional[int]]:
    """Parse `chronyc -c tracking` CSV output -> (last_offset_ms, stratum).

    chronyc -c tracking columns:
      0: reference ID
      1: reference name/IP
      2: stratum (int)
      3: ref time
      4: system time offset (seconds, float)
      5: last offset (seconds, float)
    """
    for line in csv_text.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 6:
            continue
        try:
            stratum = int(parts[2])
            sys_offset_sec = float(parts[4])
            return round(sys_offset_sec * 1000.0, 3), stratum
        except (TypeError, ValueError):
            continue
    return None, None


async def _run_cmd_stdout(cmd: list[str], timeout: float = 2.0) -> Optional[str]:
    try:
        proc = await asyncio.create_subprocess_exec(
            *cmd,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
        )
        stdout, _ = await asyncio.wait_for(proc.communicate(), timeout=timeout)
        if proc.returncode == 0:
            return stdout.decode("utf-8", errors="ignore")
    except Exception:
        pass
    return None


async def probe_local_timesync() -> LocalTimeSyncStatus:
    """Inspect local chrony daemon (if present) without blocking the event loop."""
    sources_csv = await _run_cmd_stdout(["chronyc", "-c", "sources"])
    if not sources_csv:
        return LocalTimeSyncStatus(time_source="LOCAL")

    source = parse_chrony_sources(sources_csv)
    tracking_csv = await _run_cmd_stdout(["chronyc", "-c", "tracking"])
    offset_ms, stratum = parse_chrony_tracking(tracking_csv) if tracking_csv else (None, None)
    return LocalTimeSyncStatus(
        time_source=source,
        chrony_offset_ms=offset_ms,
        stratum=stratum,
    )
