"""Zero-dependency Linux / Raspberry Pi hardware health monitor (CPU temp, load, RAM, uptime)."""

from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
from typing import Optional


@dataclass
class SystemHealth:
    cpu_temp_c: Optional[float] = None
    cpu_load_pct: Optional[float] = None
    mem_used_pct: Optional[float] = None
    uptime_sec: Optional[float] = None


def read_cpu_temp_c() -> Optional[float]:
    """Read SoC temperature in Celsius from Linux thermal zone (works on Raspberry Pi 4/5 & Orange Pi)."""
    for candidate in (
        Path("/sys/class/thermal/thermal_zone0/temp"),
        Path("/sys/class/hwmon/hwmon0/temp1_input"),
    ):
        try:
            if candidate.exists():
                raw = float(candidate.read_text(encoding="utf-8").strip())
                return round(raw / 1000.0 if raw > 200.0 else raw, 1)
        except Exception:
            continue
    return None


def read_cpu_load_pct() -> Optional[float]:
    """Estimate 1-minute CPU utilization percentage from /proc/loadavg."""
    try:
        load1 = os.getloadavg()[0]
        cores = max(1, os.cpu_count() or 1)
        return round(min(100.0, (load1 / cores) * 100.0), 1)
    except Exception:
        return None


def read_mem_used_pct() -> Optional[float]:
    """Read memory utilization percentage from /proc/meminfo."""
    meminfo = Path("/proc/meminfo")
    if not meminfo.exists():
        return None
    try:
        total_kb = 0.0
        avail_kb = 0.0
        for line in meminfo.read_text(encoding="utf-8").splitlines():
            if line.startswith("MemTotal:"):
                total_kb = float(line.split()[1])
            elif line.startswith("MemAvailable:"):
                avail_kb = float(line.split()[1])
        if total_kb > 0:
            used_pct = ((total_kb - avail_kb) / total_kb) * 100.0
            return round(max(0.0, min(100.0, used_pct)), 1)
    except Exception:
        pass
    return None


def read_uptime_sec() -> Optional[float]:
    uptime_p = Path("/proc/uptime")
    if not uptime_p.exists():
        return None
    try:
        return round(float(uptime_p.read_text(encoding="utf-8").split()[0]), 1)
    except Exception:
        return None


def probe_system_health() -> SystemHealth:
    return SystemHealth(
        cpu_temp_c=read_cpu_temp_c(),
        cpu_load_pct=read_cpu_load_pct(),
        mem_used_pct=read_mem_used_pct(),
        uptime_sec=read_uptime_sec(),
    )
