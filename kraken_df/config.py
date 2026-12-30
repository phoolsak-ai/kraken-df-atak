"""Configuration loader for Central Server and KrakenSDR Edge Agent."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any, Optional

import yaml

from kraken_df.models import BandType, FrequencyProfile, ScanChannel, ServerAppConfig


DEFAULT_VHF_UHF_PRESETS: list[FrequencyProfile] = [
    FrequencyProfile(
        name="VHF Amateur / 2m (145.000 MHz)",
        band=BandType.VHF,
        freq_mhz=145.000,
        ant_spacing_m=0.78,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF Land Mobile / Rescue (152.000 MHz)",
        band=BandType.VHF,
        freq_mhz=152.000,
        ant_spacing_m=0.75,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF High Band (168.275 MHz)",
        band=BandType.VHF,
        freq_mhz=168.275,
        ant_spacing_m=0.68,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF/UHF Dual-Use Compromised UCA (245.500 MHz)",
        band=BandType.VHF,
        freq_mhz=245.500,
        ant_spacing_m=0.30,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="UHF ISM / LoRa / Telemetry (433.920 MHz)",
        band=BandType.UHF,
        freq_mhz=433.920,
        ant_spacing_m=0.26,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=25.0,
    ),
    FrequencyProfile(
        name="UHF PMR / Commercial (446.006 MHz)",
        band=BandType.UHF,
        freq_mhz=446.006,
        ant_spacing_m=0.25,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="UHF Tactical / Trunked (462.5625 MHz)",
        band=BandType.UHF,
        freq_mhz=462.5625,
        ant_spacing_m=0.24,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
]


def default_scan_channels() -> list[ScanChannel]:
    return [
        ScanChannel(
            channel_id=f"ch-{idx + 1}",
            label=p.name.split(" (")[0],
            freq_mhz=p.freq_mhz,
            band=p.band,
            ant_spacing_m=p.ant_spacing_m,
            gain_db=p.gain_db,
            squelch_db=p.squelch_db,
            vfo_bw_khz=p.vfo_bw_khz,
            enabled=True,
        )
        for idx, p in enumerate(DEFAULT_VHF_UHF_PRESETS)
    ]


def load_yaml(path: str | Path) -> dict[str, Any]:
    file_path = Path(path)
    if not file_path.exists():
        return {}
    with file_path.open("r", encoding="utf-8") as fh:
        data = yaml.safe_load(fh)
    return data if isinstance(data, dict) else {}


def load_server_config(config_path: Optional[str] = None) -> ServerAppConfig:
    path = config_path or os.environ.get("KRAKEN_DF_CONFIG")
    raw = load_yaml(path) if path else {}
    cfg = ServerAppConfig(**raw)
    if not cfg.presets:
        cfg.presets = list(DEFAULT_VHF_UHF_PRESETS)
    if not cfg.scanner.channels:
        cfg.scanner.channels = default_scan_channels()
    return cfg
