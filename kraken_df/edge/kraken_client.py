"""Client for reading local krakensdr_doa output and applying synchronized RF tuning."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any, Optional

import httpx

from kraken_df.models import StationTuneCommand

logger = logging.getLogger(__name__)


@dataclass
class KrakenDoaReading:
    """Parsed DoA measurement from local krakensdr_doa."""

    timestamp: datetime
    doa_deg: float
    confidence: float
    power_db: float
    freq_mhz: float
    ant_arrangement: str = "UCA"
    gps_lat: Optional[float] = None
    gps_lon: Optional[float] = None
    gps_heading_deg: Optional[float] = None
    compass_heading_deg: Optional[float] = None


def _safe_float(val: Any, default: Optional[float] = None) -> Optional[float]:
    try:
        if val is None or val == "":
            return default
        return float(val)
    except (TypeError, ValueError):
        return default


def parse_doa_payload(text: str, invert_doa: bool = False) -> list[KrakenDoaReading]:
    """Parse KrakenSDR DOA_value.html (CSV, single or multi-VFO) or JSON payload.

    Official KrakenSDR DOA_value.html CSV layout:
      0: epoch_ms
      1: doa_deg (0-359)
      2: confidence
      3: max_power_db (RSSI)
      4: freq_hz
      5: antenna_arrangement (UCA / ULA)
      6: latency_ms
      7: station_id
      8: lat
      9: lon
     10: gps_heading
     11: compass_heading
     12: heading_sensor
    """
    stripped = text.strip()
    if not stripped:
        return []

    readings: list[KrakenDoaReading] = []

    # JSON format support
    if stripped.startswith("{") or stripped.startswith("["):
        try:
            data = json.loads(stripped)
        except ValueError:
            logger.debug("Ignoring malformed JSON payload from krakensdr_doa")
            return []
        items = data if isinstance(data, list) else [data]
        for item in items:
            if not isinstance(item, dict):
                continue
            ts_ms = _safe_float(item.get("timestamp_ms") or item.get("epoch_ms"))
            ts = (
                datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc)
                if ts_ms and ts_ms > 1e11
                else datetime.now(timezone.utc)
            )
            raw_doa = _safe_float(item.get("doa_deg") if "doa_deg" in item else item.get("doa"), 0.0) or 0.0
            doa = (360.0 - raw_doa) % 360.0 if invert_doa else (raw_doa % 360.0)
            freq_mhz = _safe_float(item.get("freq_mhz"))
            if freq_mhz is None:
                freq_hz = _safe_float(item.get("freq_hz"), 145_000_000.0) or 145_000_000.0
                freq_mhz = freq_hz / 1e6 if freq_hz > 10000.0 else freq_hz
            readings.append(
                KrakenDoaReading(
                    timestamp=ts,
                    doa_deg=doa,
                    confidence=_safe_float(item.get("confidence"), 0.0) or 0.0,
                    power_db=_safe_float(item.get("power_db") if "power_db" in item else item.get("rssi"), -100.0)
                    or -100.0,
                    freq_mhz=freq_mhz,
                    ant_arrangement=str(item.get("ant_arrangement", "UCA")),
                    gps_lat=_safe_float(item.get("lat")),
                    gps_lon=_safe_float(item.get("lon")),
                    gps_heading_deg=_safe_float(item.get("gps_heading")),
                    compass_heading_deg=_safe_float(item.get("compass_heading") or item.get("heading")),
                )
            )
        return readings

    # Standard KrakenSDR CSV lines (single or multi-VFO)
    for line in stripped.splitlines():
        line = line.strip()
        if not line or line.startswith("<") or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split(",")]
        if len(parts) < 5:
            continue
        epoch_ms = _safe_float(parts[0])
        raw_doa = _safe_float(parts[1])
        conf = _safe_float(parts[2])
        power = _safe_float(parts[3])
        freq_raw = _safe_float(parts[4])
        if raw_doa is None or conf is None or power is None or freq_raw is None:
            continue

        ts = (
            datetime.fromtimestamp(epoch_ms / 1000.0, tz=timezone.utc)
            if epoch_ms and epoch_ms > 1e11
            else datetime.now(timezone.utc)
        )
        doa = (360.0 - raw_doa) % 360.0 if invert_doa else (raw_doa % 360.0)
        freq_mhz = freq_raw / 1e6 if freq_raw > 10000.0 else freq_raw
        ant_arr = parts[5] if len(parts) > 5 and parts[5] else "UCA"

        gps_lat = _safe_float(parts[8]) if len(parts) > 8 else None
        gps_lon = _safe_float(parts[9]) if len(parts) > 9 else None
        if gps_lat == 0.0 and gps_lon == 0.0:
            gps_lat, gps_lon = None, None
        gps_hdg = _safe_float(parts[10]) if len(parts) > 10 else None
        cmp_hdg = _safe_float(parts[11]) if len(parts) > 11 else None

        readings.append(
            KrakenDoaReading(
                timestamp=ts,
                doa_deg=doa,
                confidence=conf,
                power_db=power,
                freq_mhz=freq_mhz,
                ant_arrangement=ant_arr,
                gps_lat=gps_lat,
                gps_lon=gps_lon,
                gps_heading_deg=gps_hdg,
                compass_heading_deg=cmp_hdg,
            )
        )

    return readings


class KrakenLocalClient:
    """Interfaces with local krakensdr_doa HTTP output and settings.json."""

    def __init__(
        self,
        doa_url: str = "http://127.0.0.1:8081/DOA_value.html",
        settings_path: Optional[str] = None,
        remote_api_url: Optional[str] = None,
        invert_doa: bool = False,
    ) -> None:
        self.doa_url = doa_url
        self.settings_path = Path(settings_path) if settings_path else None
        self.remote_api_url = remote_api_url
        self.invert_doa = invert_doa
        self._http = httpx.AsyncClient(timeout=3.0)

    async def close(self) -> None:
        await self._http.aclose()

    async def fetch_doa(self) -> list[KrakenDoaReading]:
        resp = await self._http.get(self.doa_url)
        resp.raise_for_status()
        return parse_doa_payload(resp.text, invert_doa=self.invert_doa)

    async def apply_tune_command(self, cmd: StationTuneCommand) -> dict[str, Any]:
        """Update krakensdr_doa settings.json and/or remote API for synchronized VHF/UHF tuning."""
        result: dict[str, Any] = {"ok": False, "freq_mhz": cmd.freq_mhz, "methods": []}

        # 1. Atomic update of krakensdr_doa/_share/settings.json if configured and present
        if self.settings_path and self.settings_path.exists():
            try:
                raw = json.loads(self.settings_path.read_text(encoding="utf-8"))
                raw["center_freq"] = round(cmd.freq_mhz, 6)
                raw["vfo_freq_0"] = int(round(cmd.freq_mhz * 1e6))
                if cmd.ant_spacing_m is not None:
                    raw["ant_spacing_meters"] = round(cmd.ant_spacing_m, 4)
                if cmd.gain_db is not None:
                    raw["uniform_gain"] = round(cmd.gain_db, 1)
                if cmd.squelch_db is not None:
                    raw["vfo_squelch_0"] = round(cmd.squelch_db, 1)
                if cmd.vfo_bw_khz is not None:
                    raw["vfo_bw_0"] = int(round(cmd.vfo_bw_khz * 1000))

                tmp_path = self.settings_path.with_suffix(".json.tmp")
                tmp_path.write_text(json.dumps(raw, indent=2), encoding="utf-8")
                tmp_path.replace(self.settings_path)
                result["ok"] = True
                result["methods"].append("settings.json")
                logger.info("Updated KrakenSDR settings.json -> %.4f MHz", cmd.freq_mhz)
            except Exception as exc:
                logger.error("Failed updating %s: %s", self.settings_path, exc)
                result["settings_error"] = str(exc)

        # 2. Optional HTTP POST to KrakenSDR remote API if configured
        if self.remote_api_url:
            try:
                payload = {
                    "center_freq": cmd.freq_mhz,
                    "ant_spacing_meters": cmd.ant_spacing_m,
                    "uniform_gain": cmd.gain_db,
                    "vfo_squelch_0": cmd.squelch_db,
                    "vfo_bw_0": int(cmd.vfo_bw_khz * 1000) if cmd.vfo_bw_khz else None,
                }
                payload = {k: v for k, v in payload.items() if v is not None}
                r = await self._http.post(self.remote_api_url, json=payload)
                if r.status_code < 400:
                    result["ok"] = True
                    result["methods"].append("remote_api")
            except Exception as exc:
                logger.debug("KrakenSDR remote API unavailable (%s): %s", self.remote_api_url, exc)

        return result
