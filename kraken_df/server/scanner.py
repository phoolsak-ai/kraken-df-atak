"""Synchronized 3-station VHF/UHF Auto Frequency Scanner & Hopping List controller."""

from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import logging
import time
from typing import Any, Awaitable, Callable, Optional
import uuid

from kraken_df.config import default_scan_channels
from kraken_df.models import (
    BandType,
    ScanChannel,
    ScannerConfig,
    ScannerState,
    StationTuneCommand,
    classify_band,
    recommended_uca_spacing_m,
)

logger = logging.getLogger("kraken_df.scanner")


class SynchronizedScanner:
    """Cycles all connected KrakenSDR stations across a VHF/UHF hopping list in sync.

    Features:
      - Synchronized frequency + UCA spacing tuning via Central Server broadcast
      - Configurable settle window after hopping (absorbs RTL-SDR retune / phase re-cal)
      - Hold-on-Signal: pauses/extends dwell when an active emitter is detected so all
        3 stations achieve a solid triangulated fix and publish to ATAK before advancing
      - Cap via max_hold_sec so continuous carriers don't starve other channels
    """

    def __init__(
        self,
        config: Optional[ScannerConfig] = None,
        on_tune: Optional[Callable[[StationTuneCommand], Awaitable[Any]]] = None,
        on_state_change: Optional[Callable[[], Awaitable[None]]] = None,
    ) -> None:
        self.config = config or ScannerConfig()
        if not self.config.channels:
            self.config.channels = default_scan_channels()
        self._normalize_channels()

        self._on_tune = on_tune
        self._on_state_change = on_state_change

        self.running: bool = False
        self.state: ScannerState = ScannerState.STOPPED
        self.current_index: int = -1
        self.current_channel_id: Optional[str] = None
        self.cycles_completed: int = 0

        self._hop_started_mono: float = 0.0
        self._hop_deadline_mono: float = 0.0
        self._max_deadline_mono: float = 0.0
        self._last_ui_notify_mono: float = 0.0

        self._skip_event = asyncio.Event()
        self._task: Optional[asyncio.Task[None]] = None

    def _normalize_channels(self) -> None:
        for ch in self.config.channels:
            if ch.band is None:
                ch.band = classify_band(ch.freq_mhz)
            if ch.ant_spacing_m is None:
                ch.ant_spacing_m = recommended_uca_spacing_m(ch.freq_mhz)

    def _enabled_indices(self) -> list[int]:
        return [i for i, ch in enumerate(self.config.channels) if ch.enabled]

    def current_channel(self) -> Optional[ScanChannel]:
        if 0 <= self.current_index < len(self.config.channels):
            return self.config.channels[self.current_index]
        return None

    def is_settling(self) -> bool:
        if not self.running or self.state == ScannerState.STOPPED:
            return False
        return (time.monotonic() - self._hop_started_mono) < self.config.settle_sec

    async def start(self) -> bool:
        """Start synchronized hopping across enabled VHF/UHF channels."""
        if not self._enabled_indices():
            return False
        if self.running:
            return True
        self.running = True
        self.state = ScannerState.SCANNING
        self._skip_event.clear()
        self._task = asyncio.create_task(self._run_loop())
        if self._on_state_change:
            await self._on_state_change()
        return True

    async def stop(self) -> None:
        """Stop hopping and remain on the last tuned frequency."""
        self.running = False
        self.state = ScannerState.STOPPED
        self._skip_event.set()
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass
            self._task = None
        if self._on_state_change:
            await self._on_state_change()

    async def step_next(self) -> Optional[ScanChannel]:
        """Skip immediately to the next enabled channel (works both while running and stopped)."""
        if self.running:
            self._skip_event.set()
            return self.current_channel()

        # Manual single-step when stopped
        nxt = self._pick_next_index()
        if nxt is None:
            return None
        self.current_index = nxt
        ch = self.config.channels[nxt]
        self.current_channel_id = ch.channel_id
        await self._tune_to_channel(ch)
        if self._on_state_change:
            await self._on_state_change()
        return ch

    def _pick_next_index(self) -> Optional[int]:
        enabled = self._enabled_indices()
        if not enabled:
            return None
        for idx in enabled:
            if idx > self.current_index:
                return idx
        # Wrapped around to start of list
        if self.current_index >= 0:
            self.cycles_completed += 1
        return enabled[0]

    async def _tune_to_channel(self, ch: ScanChannel) -> None:
        spacing = (
            self.config.lock_ant_spacing_m
            if self.config.lock_ant_spacing_m is not None
            else (ch.ant_spacing_m or recommended_uca_spacing_m(ch.freq_mhz))
        )
        cmd = StationTuneCommand(
            freq_mhz=ch.freq_mhz,
            ant_spacing_m=spacing,
            gain_db=ch.gain_db,
            squelch_db=ch.squelch_db,
            vfo_bw_khz=ch.vfo_bw_khz,
        )
        logger.info(
            "Scanner hop -> %s (%.4f MHz, spacing=%.3fm)",
            ch.label,
            ch.freq_mhz,
            spacing,
        )
        if self._on_tune:
            await self._on_tune(cmd)

    async def _run_loop(self) -> None:
        try:
            while self.running:
                nxt = self._pick_next_index()
                if nxt is None:
                    self.running = False
                    self.state = ScannerState.STOPPED
                    break

                self.current_index = nxt
                ch = self.config.channels[nxt]
                self.current_channel_id = ch.channel_id
                self._skip_event.clear()

                await self._tune_to_channel(ch)

                now = time.monotonic()
                dwell = ch.dwell_sec if ch.dwell_sec is not None else self.config.dwell_sec
                settle = self.config.settle_sec
                self._hop_started_mono = now
                self._hop_deadline_mono = now + settle + dwell
                self._max_deadline_mono = now + settle + dwell + self.config.max_hold_sec
                self.state = ScannerState.SETTLING if settle > 0 else ScannerState.SCANNING
                self._last_ui_notify_mono = now

                if self._on_state_change:
                    await self._on_state_change()

                while self.running and not self._skip_event.is_set():
                    now = time.monotonic()
                    if now >= self._hop_deadline_mono:
                        break

                    # Transition from SETTLING -> SCANNING once settle window elapses
                    if self.state == ScannerState.SETTLING and (now - self._hop_started_mono) >= settle:
                        self.state = ScannerState.SCANNING
                        if self._on_state_change:
                            await self._on_state_change()
                            self._last_ui_notify_mono = now

                    # Periodic UI refresh for countdown display
                    if self._on_state_change and (now - self._last_ui_notify_mono) >= 0.5:
                        self._last_ui_notify_mono = now
                        await self._on_state_change()

                    remaining = max(0.02, min(0.15, self._hop_deadline_mono - now))
                    try:
                        await asyncio.wait_for(self._skip_event.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        pass
        except asyncio.CancelledError:
            pass
        finally:
            self.running = False
            self.state = ScannerState.STOPPED
            if self._on_state_change:
                try:
                    await self._on_state_change()
                except Exception:
                    pass

    def notify_signal(
        self,
        freq_mhz: float,
        confidence: float,
        power_db: float,
        freq_tolerance_mhz: float = 0.05,
    ) -> bool:
        """Notify scanner of a live RF detection on freq_mhz; triggers Hold-on-Signal if qualified."""
        if not self.running:
            return False
        ch = self.current_channel()
        if ch is None:
            return False
        if abs(freq_mhz - ch.freq_mhz) > freq_tolerance_mhz:
            return False
        if self.is_settling():
            return False
        if confidence < self.config.min_hold_confidence or power_db < self.config.min_hold_power_db:
            return False

        ch.hit_count += 1
        ch.last_hit = datetime.now(timezone.utc)

        if self.config.hold_on_signal:
            now = time.monotonic()
            extended = min(self._max_deadline_mono, now + self.config.hold_sec)
            if extended > self._hop_deadline_mono:
                self._hop_deadline_mono = extended
            self.state = ScannerState.HOLDING
            return True
        return False

    # --- Configuration & Hopping List Management ---
    def update_config(self, new_cfg: ScannerConfig) -> ScannerConfig:
        # Preserve existing channels if caller omitted them
        if not new_cfg.channels and self.config.channels:
            new_cfg.channels = list(self.config.channels)
        self.config = new_cfg
        self._normalize_channels()
        if self.current_index >= len(self.config.channels):
            self.current_index = -1
        return self.config

    def add_channel(
        self,
        label: str,
        freq_mhz: float,
        ant_spacing_m: Optional[float] = None,
        dwell_sec: Optional[float] = None,
        gain_db: Optional[float] = None,
        squelch_db: Optional[float] = None,
        vfo_bw_khz: Optional[float] = None,
        enabled: bool = True,
        channel_id: Optional[str] = None,
    ) -> ScanChannel:
        ch = ScanChannel(
            channel_id=channel_id or f"ch-{uuid.uuid4().hex[:6]}",
            label=label.strip() or f"{freq_mhz:.3f} MHz",
            freq_mhz=round(freq_mhz, 4),
            band=classify_band(freq_mhz),
            ant_spacing_m=ant_spacing_m or recommended_uca_spacing_m(freq_mhz),
            dwell_sec=dwell_sec,
            gain_db=gain_db,
            squelch_db=squelch_db,
            vfo_bw_khz=vfo_bw_khz,
            enabled=enabled,
        )
        self.config.channels.append(ch)
        return ch

    def update_channel(self, channel_id: str, updates: dict[str, Any]) -> Optional[ScanChannel]:
        for idx, ch in enumerate(self.config.channels):
            if ch.channel_id == channel_id:
                data = ch.model_dump()
                data.update({k: v for k, v in updates.items() if v is not None or k == "dwell_sec"})
                if "freq_mhz" in updates and updates["freq_mhz"] is not None:
                    data["band"] = classify_band(float(updates["freq_mhz"]))
                updated = ScanChannel(**data)
                self.config.channels[idx] = updated
                return updated
        return None

    def remove_channel(self, channel_id: str) -> bool:
        for idx, ch in enumerate(self.config.channels):
            if ch.channel_id == channel_id:
                self.config.channels.pop(idx)
                if self.current_index >= len(self.config.channels):
                    self.current_index = -1
                return True
        return False

    def apply_band_filter(self, band_mode: str) -> list[ScanChannel]:
        """Enable channels matching 'all', 'vhf', or 'uhf'."""
        mode = band_mode.lower().strip()
        for ch in self.config.channels:
            band = ch.band or classify_band(ch.freq_mhz)
            if mode == "vhf":
                ch.enabled = band == BandType.VHF
            elif mode == "uhf":
                ch.enabled = band == BandType.UHF
            else:
                ch.enabled = True
        return self.config.channels

    def state_dict(self) -> dict[str, Any]:
        ch = self.current_channel()
        now = time.monotonic()
        remaining = max(0.0, self._hop_deadline_mono - now) if self.running else 0.0
        elapsed = max(0.0, now - self._hop_started_mono) if self.running else 0.0
        total_window = max(0.1, self._hop_deadline_mono - self._hop_started_mono) if self.running else 1.0
        progress_pct = min(100.0, max(0.0, (elapsed / total_window) * 100.0)) if self.running else 0.0

        return {
            "running": self.running,
            "state": self.state.value,
            "current_index": self.current_index,
            "current_channel_id": self.current_channel_id,
            "current_channel": ch.model_dump(mode="json") if ch else None,
            "remaining_sec": round(remaining, 1),
            "progress_pct": round(progress_pct, 1),
            "cycles_completed": self.cycles_completed,
            "enabled_count": len(self._enabled_indices()),
            "total_count": len(self.config.channels),
            "config": self.config.model_dump(mode="json"),
        }
