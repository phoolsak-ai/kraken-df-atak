"""Async multi-transport ATAK CoT publisher (UDP Multicast, UDP Unicast, TAK Server TCP/TLS)."""

from __future__ import annotations

import asyncio
from collections import deque
from datetime import datetime, timezone
import logging
import socket
import ssl
import struct
import time
from typing import Any, Optional

from kraken_df.atak.cot import (
    build_error_ellipse_cot,
    build_lob_cot,
    build_station_cot,
    build_target_cot,
)
from kraken_df.models import AtakTransportConfig, StationStatus, TargetTrack, TrackState

logger = logging.getLogger(__name__)


def _parse_host_port(spec: str, default_port: int = 4242) -> tuple[str, int]:
    spec = spec.strip()
    if ":" in spec:
        host, port_s = spec.rsplit(":", 1)
        return host.strip(), int(port_s.strip())
    return spec, default_port


class AtakPublisher:
    """Publishes CoT XML events simultaneously across configured ATAK transports."""

    def __init__(self, config: Optional[AtakTransportConfig] = None) -> None:
        self.config = config or AtakTransportConfig()
        self._udp_mcast_sock: Optional[socket.socket] = None
        self._udp_ucast_sock: Optional[socket.socket] = None
        self._tak_reader: Optional[asyncio.StreamReader] = None
        self._tak_writer: Optional[asyncio.StreamWriter] = None
        self._tak_drain_task: Optional[asyncio.Task[None]] = None
        self._tak_lock = asyncio.Lock()
        self._last_tak_attempt: float = 0.0
        self._last_publish_ts: dict[str, float] = {}

        # Live diagnostics for Web Dashboard
        self.packets_sent: int = 0
        self.bytes_sent: int = 0
        self.last_error: Optional[str] = None
        self.tak_connected: bool = False
        self.recent_cot: deque[dict[str, Any]] = deque(maxlen=25)

    def _ensure_udp_sockets(self) -> None:
        if self.config.udp_multicast_enabled and self._udp_mcast_sock is None:
            sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)
            ttl = struct.pack("b", max(1, min(self.config.udp_multicast_ttl, 32)))
            sock.setsockopt(socket.IPPROTO_IP, socket.IP_MULTICAST_TTL, ttl)
            if self.config.udp_multicast_iface:
                sock.setsockopt(
                    socket.IPPROTO_IP,
                    socket.IP_MULTICAST_IF,
                    socket.inet_aton(self.config.udp_multicast_iface),
                )
            self._udp_mcast_sock = sock

        if self.config.udp_unicast_enabled and self._udp_ucast_sock is None:
            self._udp_ucast_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM, socket.IPPROTO_UDP)

    def _build_tls_context(self) -> ssl.SSLContext:
        ctx = ssl.create_default_context(ssl.Purpose.SERVER_AUTH)
        if self.config.tak_server_ca_cert:
            ctx.load_verify_locations(cafile=self.config.tak_server_ca_cert)
            ctx.check_hostname = bool(self.config.tak_server_verify_hostname)
        else:
            # Cannot enable check_hostname when verify_mode is CERT_NONE
            ctx.check_hostname = False
            ctx.verify_mode = ssl.CERT_NONE
        if self.config.tak_server_client_cert:
            ctx.load_cert_chain(
                certfile=self.config.tak_server_client_cert,
                keyfile=self.config.tak_server_client_key,
            )
        return ctx

    async def _tak_drain_loop(self, reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
        """Continuously drain incoming TAK Server traffic so OS TCP receive buffers never stall."""
        try:
            while True:
                chunk = await reader.read(4096)
                if not chunk:
                    # Remote TAK Server closed the socket
                    break
        except asyncio.CancelledError:
            return
        except Exception as exc:
            logger.debug("TAK Server reader loop ended: %s", exc)
        finally:
            if self._tak_writer is writer:
                self.tak_connected = False
                self._tak_writer = None
                self._tak_reader = None
                try:
                    writer.close()
                except Exception:
                    pass

    async def _ensure_tak_connection(self) -> bool:
        if not self.config.tak_server_enabled:
            return False
        if self._tak_writer is not None and not self._tak_writer.is_closing():
            self.tak_connected = True
            return True

        now = time.monotonic()
        if now - self._last_tak_attempt < 5.0:
            return False
        self._last_tak_attempt = now

        async with self._tak_lock:
            if self._tak_writer is not None and not self._tak_writer.is_closing():
                self.tak_connected = True
                return True
            try:
                ssl_ctx = self._build_tls_context() if self.config.tak_server_use_tls else None
                reader, writer = await asyncio.wait_for(
                    asyncio.open_connection(
                        self.config.tak_server_host,
                        self.config.tak_server_port,
                        ssl=ssl_ctx,
                    ),
                    timeout=5.0,
                )
                self._tak_reader, self._tak_writer = reader, writer
                if self._tak_drain_task is not None and not self._tak_drain_task.done():
                    self._tak_drain_task.cancel()
                self._tak_drain_task = asyncio.create_task(self._tak_drain_loop(reader, writer))
                self.tak_connected = True
                self.last_error = None
                logger.info(
                    "Connected to TAK Server %s:%d (TLS=%s)",
                    self.config.tak_server_host,
                    self.config.tak_server_port,
                    self.config.tak_server_use_tls,
                )
                return True
            except Exception as exc:
                self.tak_connected = False
                self.last_error = f"TAK Server connect error: {exc}"
                logger.warning(self.last_error)
                return False

    async def update_config(self, config: AtakTransportConfig) -> None:
        """Apply updated ATAK config dynamically without restarting the server."""
        await self.close()
        self.config = config
        self.last_error = None

    async def close(self) -> None:
        for sock in (self._udp_mcast_sock, self._udp_ucast_sock):
            if sock is not None:
                try:
                    sock.close()
                except OSError:
                    pass
        self._udp_mcast_sock = None
        self._udp_ucast_sock = None

        if self._tak_drain_task is not None:
            self._tak_drain_task.cancel()
            try:
                await self._tak_drain_task
            except asyncio.CancelledError:
                pass
            self._tak_drain_task = None

        if self._tak_writer is not None:
            try:
                self._tak_writer.close()
                await asyncio.wait_for(self._tak_writer.wait_closed(), timeout=2.0)
            except Exception:
                pass
        self._tak_writer = None
        self._tak_reader = None
        self.tak_connected = False

    async def send_raw_cot(self, xml_str: str, label: str = "cot") -> bool:
        """Send a single CoT XML message to all enabled transports."""
        if not self.config.enabled:
            return False

        payload = xml_str.encode("utf-8")
        sent_any = False
        self._ensure_udp_sockets()

        # 1. UDP Multicast
        if self.config.udp_multicast_enabled and self._udp_mcast_sock is not None:
            try:
                self._udp_mcast_sock.sendto(
                    payload,
                    (self.config.udp_multicast_group, self.config.udp_multicast_port),
                )
                sent_any = True
            except OSError as exc:
                self.last_error = f"UDP Multicast error: {exc}"
                logger.warning(self.last_error)

        # 2. UDP Unicast
        if self.config.udp_unicast_enabled and self._udp_ucast_sock is not None:
            for target in self.config.udp_unicast_targets:
                if not target.strip():
                    continue
                try:
                    host, port = _parse_host_port(target)
                    self._udp_ucast_sock.sendto(payload, (host, port))
                    sent_any = True
                except Exception as exc:
                    self.last_error = f"UDP Unicast ({target}) error: {exc}"
                    logger.warning(self.last_error)

        # 3. TAK Server TCP / TLS (serialized with lock + bounded drain timeout)
        if self.config.tak_server_enabled:
            if await self._ensure_tak_connection():
                async with self._tak_lock:
                    writer = self._tak_writer
                    if writer is not None and not writer.is_closing():
                        try:
                            writer.write(payload + b"\n")
                            await asyncio.wait_for(writer.drain(), timeout=3.0)
                            sent_any = True
                        except Exception as exc:
                            self.last_error = f"TAK Server write error: {exc}"
                            logger.warning(self.last_error)
                            self.tak_connected = False
                            if self._tak_drain_task is not None:
                                self._tak_drain_task.cancel()
                                self._tak_drain_task = None
                            try:
                                writer.close()
                            except Exception:
                                pass
                            self._tak_writer = None
                            self._tak_reader = None

        if sent_any:
            self.packets_sent += 1
            self.bytes_sent += len(payload)

        self.recent_cot.appendleft(
            {
                "timestamp": datetime.now(timezone.utc).isoformat(),
                "label": label,
                "sent": sent_any,
                "xml": xml_str,
            }
        )
        return sent_any

    def _should_publish(self, key: str, force: bool = False) -> bool:
        if force:
            return True
        now = time.monotonic()
        last = self._last_publish_ts.get(key, 0.0)
        if now - last >= self.config.min_publish_interval_sec:
            self._last_publish_ts[key] = now
            return True
        return False

    async def publish_station(self, station: StationStatus, force: bool = False) -> None:
        if not self.config.enabled:
            return
        if self.config.publish_stations and self._should_publish(f"st:{station.station_id}", force):
            xml = build_station_cot(station, self.config)
            await self.send_raw_cot(xml, label=f"STATION:{station.callsign}")
        if (
            self.config.publish_lobs
            and station.last_bearing_deg is not None
            and self._should_publish(f"lob:{station.station_id}", force)
        ):
            lob_xml = build_lob_cot(station, self.config)
            if lob_xml:
                await self.send_raw_cot(lob_xml, label=f"LOB:{station.callsign}")

    async def publish_track(self, track: TargetTrack, force: bool = False) -> None:
        if not self.config.enabled:
            return
        if track.state != TrackState.CONFIRMED and not force:
            return
        if not self._should_publish(f"trk:{track.track_id}", force):
            return

        target_xml = build_target_cot(track, self.config)
        await self.send_raw_cot(target_xml, label=f"TARGET:{track.callsign}")

        if self.config.publish_error_ellipse:
            ellipse_xml = build_error_ellipse_cot(track, self.config)
            await self.send_raw_cot(ellipse_xml, label=f"ELLIPSE:{track.callsign}")

    def status_summary(self) -> dict[str, Any]:
        return {
            "enabled": self.config.enabled,
            "udp_multicast": {
                "enabled": self.config.udp_multicast_enabled,
                "target": f"{self.config.udp_multicast_group}:{self.config.udp_multicast_port}",
            },
            "udp_unicast": {
                "enabled": self.config.udp_unicast_enabled,
                "targets": self.config.udp_unicast_targets,
            },
            "tak_server": {
                "enabled": self.config.tak_server_enabled,
                "target": f"{self.config.tak_server_host}:{self.config.tak_server_port}",
                "use_tls": self.config.tak_server_use_tls,
                "connected": self.tak_connected,
            },
            "packets_sent": self.packets_sent,
            "bytes_sent": self.bytes_sent,
            "last_error": self.last_error,
        }
