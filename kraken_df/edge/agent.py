"""KrakenSDR Edge Station Agent daemon.

Runs on each of the 3 KrakenSDR nodes (Raspberry Pi / Orange Pi / Mini PC):
  - Polls local krakensdr_doa (/DOA_value.html)
  - Resolves Fixed or Mobile GPS/Heading pose
  - Computes calibrated True North bearing
  - Streams BearingReports over WebSocket (with HTTP fallback) to Central Server
  - Listens for synchronized VHF/UHF tuning commands from Central Server

Usage:
  python -m kraken_df.edge.agent --config config/station.example.yaml
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
from typing import Any, Optional

import httpx
import websockets

from pathlib import Path
import time

import yaml

from kraken_df.config import load_yaml
from kraken_df.edge.gps_heading import PoseProvider, compute_true_bearing
from kraken_df.edge.kraken_client import KrakenLocalClient
from kraken_df.edge.syshealth import SystemHealth, probe_system_health
from kraken_df.edge.timesync import (
    LocalTimeSyncStatus,
    compute_ntp_offset_rtt_ms,
    probe_local_timesync,
)
from kraken_df.models import BearingReport, StationCalibrateCommand, StationMode, StationTuneCommand

logger = logging.getLogger("kraken_df.edge")


class KrakenEdgeAgent:
    """Async agent running alongside krakensdr_doa on a field node."""

    def __init__(self, cfg: dict[str, Any], config_path: Optional[str] = None) -> None:
        self._config_path = Path(config_path) if config_path else None
        self.station_id: str = cfg.get("station_id", "kraken-1")
        self.callsign: str = cfg.get("callsign", self.station_id.upper())
        self.mode = StationMode(cfg.get("mode", "fixed"))
        self.cal_offset_deg: float = float(cfg.get("cal_offset_deg", 0.0))
        self.magnetic_declination_deg: float = float(cfg.get("magnetic_declination_deg", 0.0))
        self.poll_interval_sec: float = float(cfg.get("poll_interval_sec", 0.5))
        self.timesync_interval_sec: float = float(cfg.get("timesync_interval_sec", 10.0))
        self.min_confidence: float = float(cfg.get("min_confidence", 1.0))
        self.min_power_db: float = float(cfg.get("min_power_db", -95.0))
        self.ant_spacing_m: float = float(cfg.get("ant_spacing_m", 0.30))

        self.server_ws_url: str = cfg.get(
            "server_ws_url", f"ws://127.0.0.1:8080/ws/station/{self.station_id}"
        )
        self.server_http_url: str = cfg.get(
            "server_http_url", "http://127.0.0.1:8080/api/v1/bearings"
        )

        self.kraken = KrakenLocalClient(
            doa_url=cfg.get("kraken_doa_url", "http://127.0.0.1:8081/DOA_value.html"),
            settings_path=cfg.get("kraken_settings_path"),
            remote_api_url=cfg.get("kraken_remote_api_url"),
            invert_doa=bool(cfg.get("invert_doa", False)),
        )
        self.pose = PoseProvider(
            mode=self.mode,
            fixed_lat=float(cfg.get("fixed_lat", 13.7563)),
            fixed_lon=float(cfg.get("fixed_lon", 100.5018)),
            fixed_alt_m=float(cfg.get("fixed_alt_m", 0.0)),
            fixed_heading_deg=float(cfg.get("fixed_heading_deg", 0.0)),
            gps_source=str(cfg.get("gps_source", "kraken")),
            gpsd_host=str(cfg.get("gpsd_host", "127.0.0.1")),
            gpsd_port=int(cfg.get("gpsd_port", 2947)),
        )
        self._http = httpx.AsyncClient(timeout=4.0)
        self._ws: Any = None
        self._running = False
        self._local_timesync = LocalTimeSyncStatus()
        self._sys_health: SystemHealth = probe_system_health()

    def apply_calibration(self, cmd: StationCalibrateCommand) -> dict[str, Any]:
        """Update antenna calibration offset live and optionally persist to station.yaml."""
        self.cal_offset_deg = round(float(cmd.cal_offset_deg), 2)
        persisted = False
        if cmd.persist and self._config_path and self._config_path.exists():
            try:
                raw = load_yaml(self._config_path)
                raw["cal_offset_deg"] = self.cal_offset_deg
                tmp = self._config_path.with_suffix(".yaml.tmp")
                tmp.write_text(yaml.safe_dump(raw, sort_keys=False, allow_unicode=True), encoding="utf-8")
                tmp.replace(self._config_path)
                persisted = True
            except Exception as exc:
                logger.warning("Failed persisting cal_offset_deg to %s: %s", self._config_path, exc)
        logger.info("Applied cal_offset_deg=%.2f (persisted=%s)", self.cal_offset_deg, persisted)
        return {"ok": True, "cal_offset_deg": self.cal_offset_deg, "persisted": persisted}

    async def _poll_and_build_reports(self) -> list[BearingReport]:
        readings = await self.kraken.fetch_doa()
        reports: list[BearingReport] = []
        for rd in readings:
            self.pose.update_from_kraken(rd)
            if rd.confidence < self.min_confidence or rd.power_db < self.min_power_db:
                continue
            p = self.pose.get_pose()
            true_brg = compute_true_bearing(
                rd.doa_deg,
                p.heading_deg,
                self.cal_offset_deg,
                self.magnetic_declination_deg,
            )
            reports.append(
                BearingReport(
                    station_id=self.station_id,
                    callsign=self.callsign,
                    timestamp=rd.timestamp,
                    mode=self.mode,
                    lat=p.lat,
                    lon=p.lon,
                    alt_m=p.alt_m,
                    heading_deg=p.heading_deg,
                    speed_mps=p.speed_mps,
                    freq_mhz=round(rd.freq_mhz, 4),
                    doa_relative_deg=round(rd.doa_deg, 2),
                    true_bearing_deg=round(true_brg, 2),
                    confidence=round(rd.confidence, 2),
                    power_db=round(rd.power_db, 1),
                    ant_spacing_m=self.ant_spacing_m,
                    gps_fix=p.has_gps_lock,
                    time_source=self._local_timesync.time_source,
                    chrony_offset_ms=self._local_timesync.chrony_offset_ms,
                    cal_offset_deg=self.cal_offset_deg,
                    cpu_temp_c=self._sys_health.cpu_temp_c,
                    cpu_load_pct=self._sys_health.cpu_load_pct,
                    mem_used_pct=self._sys_health.mem_used_pct,
                    uptime_sec=self._sys_health.uptime_sec,
                )
            )
        return reports

    async def _ws_command_listener(self) -> None:
        """Maintain persistent WebSocket to Central Server for telemetry, time-sync, calibration, and tuning."""
        while self._running:
            try:
                async with websockets.connect(self.server_ws_url, ping_interval=20) as ws:
                    self._ws = ws
                    logger.info("Connected to Central Server WS: %s", self.server_ws_url)
                    self._local_timesync = await probe_local_timesync()
                    self._sys_health = probe_system_health()
                    p = self.pose.get_pose()
                    await ws.send(
                        json.dumps(
                            {
                                "type": "hello",
                                "station_id": self.station_id,
                                "callsign": self.callsign,
                                "mode": self.mode.value,
                                "lat": p.lat,
                                "lon": p.lon,
                                "alt_m": p.alt_m,
                                "heading_deg": p.heading_deg,
                                "cal_offset_deg": self.cal_offset_deg,
                                "ant_spacing_m": self.ant_spacing_m,
                                "gps_fix": p.has_gps_lock,
                                "time_source": self._local_timesync.time_source,
                                "cpu_temp_c": self._sys_health.cpu_temp_c,
                                "cpu_load_pct": self._sys_health.cpu_load_pct,
                                "mem_used_pct": self._sys_health.mem_used_pct,
                                "uptime_sec": self._sys_health.uptime_sec,
                            }
                        )
                    )
                    # Immediate initial NTP-style time-sync handshake
                    await ws.send(json.dumps({"type": "time_sync_req", "t1_ms": time.time() * 1000.0}))

                    async for raw_msg in ws:
                        try:
                            msg = json.loads(raw_msg)
                            if msg.get("command") == "tune":
                                cmd = StationTuneCommand(**msg)
                                if cmd.ant_spacing_m is not None:
                                    self.ant_spacing_m = cmd.ant_spacing_m
                                res = await self.kraken.apply_tune_command(cmd)
                                await ws.send(json.dumps({"type": "tune_ack", **res}))
                            elif msg.get("command") == "calibrate":
                                cal_cmd = StationCalibrateCommand(**msg)
                                res = self.apply_calibration(cal_cmd)
                                await ws.send(json.dumps({"type": "calibrate_ack", **res}))
                            elif msg.get("type") == "time_sync_res":
                                t4_ms = time.time() * 1000.0
                                offset_ms, rtt_ms = compute_ntp_offset_rtt_ms(
                                    float(msg["t1_ms"]),
                                    float(msg["t2_ms"]),
                                    float(msg["t3_ms"]),
                                    t4_ms,
                                )
                                p = self.pose.get_pose()
                                self._sys_health = probe_system_health()
                                await ws.send(
                                    json.dumps(
                                        {
                                            "type": "time_sync_report",
                                            "clock_offset_ms": offset_ms,
                                            "rtt_ms": rtt_ms,
                                            "time_source": self._local_timesync.time_source,
                                            "chrony_offset_ms": self._local_timesync.chrony_offset_ms,
                                            "gps_fix": p.has_gps_lock,
                                            "cpu_temp_c": self._sys_health.cpu_temp_c,
                                            "cpu_load_pct": self._sys_health.cpu_load_pct,
                                            "mem_used_pct": self._sys_health.mem_used_pct,
                                            "uptime_sec": self._sys_health.uptime_sec,
                                        }
                                    )
                                )
                        except Exception as exc:
                            logger.warning("Failed handling WS command: %s", exc)
            except asyncio.CancelledError:
                break
            except Exception as exc:
                self._ws = None
                logger.warning("Central Server WS disconnected (%s), retrying in 4s...", exc)
                await asyncio.sleep(4.0)

    async def _timesync_loop(self) -> None:
        """Periodically probe local chrony GPS/NTP source, Pi health, and server clock offset."""
        while self._running:
            try:
                self._local_timesync = await probe_local_timesync()
                self._sys_health = probe_system_health()
                if self._ws is not None:
                    await self._ws.send(
                        json.dumps({"type": "time_sync_req", "t1_ms": time.time() * 1000.0})
                    )
            except asyncio.CancelledError:
                break
            except Exception:
                pass
            await asyncio.sleep(self.timesync_interval_sec)

    async def _poll_loop(self) -> None:
        last_warn_mono = 0.0
        while self._running:
            try:
                reports = await self._poll_and_build_reports()
                for rep in reports:
                    payload = rep.model_dump(mode="json")
                    if self._ws is not None:
                        try:
                            await self._ws.send(json.dumps({"type": "bearing", "data": payload}))
                            continue
                        except Exception:
                            self._ws = None
                    # Fallback to HTTP POST
                    resp = await self._http.post(self.server_http_url, json=payload)
                    resp.raise_for_status()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                now_m = time.monotonic()
                if now_m - last_warn_mono >= 30.0:
                    logger.warning("Edge poll/send cycle failed (WS & HTTP): %s", exc)
                    last_warn_mono = now_m
                else:
                    logger.debug("Poll/send cycle warning: %s", exc)
            await asyncio.sleep(self.poll_interval_sec)

    async def run(self) -> None:
        self._running = True
        self.pose.start()
        logger.info(
            "Starting KrakenEdgeAgent [%s / %s] mode=%s",
            self.station_id,
            self.callsign,
            self.mode.value,
        )
        ws_task = asyncio.create_task(self._ws_command_listener())
        poll_task = asyncio.create_task(self._poll_loop())
        ts_task = asyncio.create_task(self._timesync_loop())
        try:
            await asyncio.gather(ws_task, poll_task, ts_task)
        finally:
            self._running = False
            ws_task.cancel()
            poll_task.cancel()
            ts_task.cancel()
            await self.pose.stop()
            await self.kraken.close()
            await self._http.aclose()


def main(argv: Optional[list[str]] = None) -> None:
    parser = argparse.ArgumentParser(description="KrakenSDR Edge Station Agent")
    parser.add_argument("--config", required=True, help="Path to station YAML config file")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
    )
    cfg = load_yaml(args.config)
    agent = KrakenEdgeAgent(cfg, config_path=args.config)
    asyncio.run(agent.run())


if __name__ == "__main__":
    main()
