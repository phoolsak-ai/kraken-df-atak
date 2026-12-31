"""Watchlist frequency monitoring, Geofence point-in-polygon detection, and Telegram/Webhook alerting."""

from __future__ import annotations

import asyncio
from collections import deque
import logging
import time
from typing import Any, Optional
import uuid

import httpx

from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.models import (
    AlertChannelConfig,
    AlertEvent,
    GeofenceZone,
    TargetTrack,
    WatchlistEntry,
)

logger = logging.getLogger("kraken_df.alerts")


def point_in_polygon(lat: float, lon: float, polygon: list[tuple[float, float]]) -> bool:
    """Standard ray-casting algorithm checking if (lat, lon) lies inside a closed polygon."""
    n = len(polygon)
    if n < 3:
        return False
    inside = False
    j = n - 1
    for i in range(n):
        yi, xi = polygon[i]
        yj, xj = polygon[j]
        intersects = ((yi > lat) != (yj > lat)) and (
            lon < (xj - xi) * (lat - yi) / (yj - yi + 1e-15) + xi
        )
        if intersects:
            inside = not inside
        j = i
    return inside


class AlertEngine:
    """Evaluates confirmed tracks against Watchlist frequencies and Geofence zones."""

    def __init__(
        self,
        config: Optional[AlertChannelConfig] = None,
        watchlist: Optional[list[WatchlistEntry]] = None,
        geofences: Optional[list[GeofenceZone]] = None,
    ) -> None:
        self.config = config or AlertChannelConfig()
        self.watchlist: list[WatchlistEntry] = list(watchlist or [])
        self.geofences: list[GeofenceZone] = list(geofences or [])
        self.recent_events: deque[AlertEvent] = deque(maxlen=60)
        self._last_fired: dict[str, float] = {}
        self._http = httpx.AsyncClient(timeout=5.0)
        self.last_dispatch_error: Optional[str] = None

    async def close(self) -> None:
        await self._http.aclose()

    def update_config(self, cfg: AlertChannelConfig) -> AlertChannelConfig:
        self.config = cfg
        return self.config

    # --- Watchlist CRUD ---
    def add_watchlist(
        self,
        label: str,
        freq_mhz: float,
        tolerance_mhz: float = 0.05,
        cot_type: str = "a-h-G-E-S",
        priority: str = "high",
        enabled: bool = True,
        entry_id: Optional[str] = None,
    ) -> WatchlistEntry:
        entry = WatchlistEntry(
            entry_id=entry_id or f"wl-{uuid.uuid4().hex[:6]}",
            label=label.strip() or f"{freq_mhz:.3f} MHz",
            freq_mhz=round(freq_mhz, 4),
            tolerance_mhz=tolerance_mhz,
            cot_type=cot_type,
            priority=priority,
            enabled=enabled,
        )
        self.watchlist.append(entry)
        return entry

    def remove_watchlist(self, entry_id: str) -> bool:
        for i, w in enumerate(self.watchlist):
            if w.entry_id == entry_id:
                self.watchlist.pop(i)
                return True
        return False

    # --- Geofence CRUD ---
    def add_geofence(
        self,
        name: str,
        polygon: list[tuple[float, float]],
        cot_type: str = "a-h-G-E-S",
        enabled: bool = True,
        zone_id: Optional[str] = None,
    ) -> GeofenceZone:
        zone = GeofenceZone(
            zone_id=zone_id or f"gf-{uuid.uuid4().hex[:6]}",
            name=name.strip() or "Restricted Zone",
            polygon=polygon,
            cot_type=cot_type,
            enabled=enabled,
        )
        self.geofences.append(zone)
        return zone

    def remove_geofence(self, zone_id: str) -> bool:
        for i, g in enumerate(self.geofences):
            if g.zone_id == zone_id:
                self.geofences.pop(i)
                return True
        return False

    def evaluate_track(self, track: TargetTrack) -> tuple[TargetTrack, list[AlertEvent]]:
        """Check track against Watchlist and Geofences.

        Returns (possibly escalated TargetTrack, list of newly triggered AlertEvents).
        """
        if not self.config.enabled:
            return track, []

        matched_tags: list[str] = []
        cot_override: Optional[str] = None
        new_events: list[AlertEvent] = []
        now_mono = time.monotonic()
        mgrs = track.mgrs or wgs84_to_mgrs(track.lat, track.lon)

        # 1. Watchlist frequency rules
        for wl in self.watchlist:
            if not wl.enabled:
                continue
            if abs(track.freq_mhz - wl.freq_mhz) <= wl.tolerance_mhz:
                tag = f"WATCHLIST:{wl.label}"
                matched_tags.append(tag)
                cot_override = wl.cot_type
                key = f"wl:{wl.entry_id}:{track.track_id}"
                if now_mono - self._last_fired.get(key, -1e9) >= self.config.cooldown_sec:
                    self._last_fired[key] = now_mono
                    ev = AlertEvent(
                        alert_id=f"alt-{uuid.uuid4().hex[:8]}",
                        rule_type="watchlist",
                        rule_id=wl.entry_id,
                        rule_name=wl.label,
                        track_id=track.track_id,
                        callsign=track.callsign,
                        freq_mhz=track.freq_mhz,
                        lat=track.lat,
                        lon=track.lon,
                        mgrs=mgrs,
                        cep_m=track.ellipse.cep_m,
                        cot_type_override=wl.cot_type,
                        message=(
                            f"[WATCHLIST] {wl.label} ({track.freq_mhz:.4f} MHz) detected at "
                            f"{track.lat:.5f}, {track.lon:.5f} (MGRS {mgrs}, CEP ±{track.ellipse.cep_m:.0f}m)"
                        ),
                    )
                    self.recent_events.appendleft(ev)
                    new_events.append(ev)

        # 2. Geofence polygon rules
        for gf in self.geofences:
            if not gf.enabled:
                continue
            if point_in_polygon(track.lat, track.lon, gf.polygon):
                tag = f"GEOFENCE:{gf.name}"
                matched_tags.append(tag)
                cot_override = gf.cot_type
                key = f"gf:{gf.zone_id}:{track.track_id}"
                if now_mono - self._last_fired.get(key, -1e9) >= self.config.cooldown_sec:
                    self._last_fired[key] = now_mono
                    ev = AlertEvent(
                        alert_id=f"alt-{uuid.uuid4().hex[:8]}",
                        rule_type="geofence",
                        rule_id=gf.zone_id,
                        rule_name=gf.name,
                        track_id=track.track_id,
                        callsign=track.callsign,
                        freq_mhz=track.freq_mhz,
                        lat=track.lat,
                        lon=track.lon,
                        mgrs=mgrs,
                        cep_m=track.ellipse.cep_m,
                        cot_type_override=gf.cot_type,
                        message=(
                            f"[GEOFENCE] Emitter {track.callsign} ({track.freq_mhz:.4f} MHz) inside "
                            f"'{gf.name}' at {track.lat:.5f}, {track.lon:.5f} (MGRS {mgrs})"
                        ),
                    )
                    self.recent_events.appendleft(ev)
                    new_events.append(ev)

        if matched_tags or cot_override:
            track = track.model_copy(
                update={
                    "cot_type_override": cot_override or track.cot_type_override,
                    "alert_tags": matched_tags,
                }
            )
        return track, new_events

    async def dispatch_notifications(self, events: list[AlertEvent]) -> None:
        """Fire Telegram and/or Webhook notifications asynchronously without blocking fusion."""
        if not events:
            return
        for ev in events:
            if (
                self.config.telegram_enabled
                and self.config.telegram_bot_token
                and self.config.telegram_chat_id
            ):
                asyncio.create_task(self._send_telegram(ev))
            if self.config.webhook_enabled and self.config.webhook_url:
                asyncio.create_task(self._send_webhook(ev))

    async def _send_telegram(self, ev: AlertEvent) -> None:
        import html as _html

        url = f"https://api.telegram.org/bot{self.config.telegram_bot_token}/sendMessage"
        maps_url = f"https://maps.google.com/?q={ev.lat:.6f},{ev.lon:.6f}"
        rule_type = _html.escape(ev.rule_type.upper())
        rule_name = _html.escape(ev.rule_name)
        callsign = _html.escape(ev.callsign)
        mgrs = _html.escape(ev.mgrs)
        text = (
            f"🚨 <b>KRAKEN-DF ALERT ({rule_type})</b>\n"
            f"<b>Rule:</b> {rule_name}\n"
            f"<b>Target:</b> {callsign} (<code>{ev.freq_mhz:.4f} MHz</code>)\n"
            f"<b>Lat/Lon:</b> <code>{ev.lat:.6f}, {ev.lon:.6f}</code>\n"
            f"<b>MGRS:</b> <code>{mgrs}</code>\n"
            f"<b>95% CEP:</b> ±{ev.cep_m:.0f} m\n"
            f'<a href="{maps_url}">Open in Google Maps</a>'
        )
        try:
            r = await self._http.post(
                url,
                json={
                    "chat_id": self.config.telegram_chat_id,
                    "text": text,
                    "parse_mode": "HTML",
                    "disable_web_page_preview": True,
                },
            )
            if r.status_code >= 400:
                self.last_dispatch_error = f"Telegram HTTP {r.status_code}: {r.text[:120]}"
            else:
                self.last_dispatch_error = None
        except Exception as exc:
            self.last_dispatch_error = f"Telegram error: {exc}"
            logger.warning(self.last_dispatch_error)

    async def _send_webhook(self, ev: AlertEvent) -> None:
        if not self.config.webhook_url:
            return
        payload = ev.model_dump(mode="json")
        payload["google_maps_url"] = f"https://maps.google.com/?q={ev.lat:.6f},{ev.lon:.6f}"
        try:
            r = await self._http.post(self.config.webhook_url, json=payload)
            if r.status_code >= 400:
                self.last_dispatch_error = f"Webhook HTTP {r.status_code}"
            else:
                self.last_dispatch_error = None
        except Exception as exc:
            self.last_dispatch_error = f"Webhook error: {exc}"
            logger.warning(self.last_dispatch_error)

    def state_dict(self) -> dict[str, Any]:
        # Mask bot token in public dashboard snapshot
        cfg_dump = self.config.model_dump(mode="json")
        if cfg_dump.get("telegram_bot_token"):
            tok = str(cfg_dump["telegram_bot_token"])
            cfg_dump["telegram_bot_token_set"] = True
            cfg_dump["telegram_bot_token"] = f"{tok[:6]}...{tok[-4:]}" if len(tok) > 12 else "***"
        else:
            cfg_dump["telegram_bot_token_set"] = False

        return {
            "config": cfg_dump,
            "watchlist": [w.model_dump(mode="json") for w in self.watchlist],
            "geofences": [g.model_dump(mode="json") for g in self.geofences],
            "recent_events": [e.model_dump(mode="json") for e in list(self.recent_events)[:20]],
            "last_dispatch_error": self.last_dispatch_error,
        }
