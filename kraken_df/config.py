"""Configuration loader, Thailand Area Presets, and VHF High (136-174) / UHF (400-470) profiles."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any, Optional

import yaml

from kraken_df.models import AreaConfig, BandType, FrequencyProfile, ScanChannel, ServerAppConfig


# Thailand regional area presets (editable & savable to custom Lat/Lon from Web UI or server.yaml)
THAILAND_AREA_PRESETS: list[AreaConfig] = [
    AreaConfig(
        name="กรุงเทพฯ / ปริมณฑล (Bangkok Metro)",
        center_lat=13.7563,
        center_lon=100.5018,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="เชียงใหม่ / ภาคเหนือ (Chiang Mai)",
        center_lat=18.7883,
        center_lon=98.9853,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="ขอนแก่น / อีสานกลาง (Khon Kaen)",
        center_lat=16.4419,
        center_lon=102.8360,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="นครราชสีมา / โคราช (Nakhon Ratchasima)",
        center_lat=14.9799,
        center_lon=102.0978,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="ชลบุรี / สัตหีบ / ภาคตะวันออก (Chonburi - Sattahip)",
        center_lat=12.6664,
        center_lon=100.9007,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="สงขลา / หาดใหญ่ / ภาคใต้ (Hat Yai - Songkhla)",
        center_lat=7.0086,
        center_lon=100.4747,
        zoom=12,
        baseline_km=10.0,
    ),
    AreaConfig(
        name="ภูเก็ต / อันดามัน (Phuket)",
        center_lat=7.8804,
        center_lon=98.3923,
        zoom=12,
        baseline_km=8.0,
    ),
]


# Tailored for Thailand VHF High (136-174 MHz) & UHF Commercial / PMR / ISM (400-470 MHz)
DEFAULT_VHF_UHF_PRESETS: list[FrequencyProfile] = [
    # --- VHF High Band (136 - 174 MHz) ---
    FrequencyProfile(
        name="VHF High Tactical / Low (138.000 MHz)",
        band=BandType.VHF,
        freq_mhz=138.000,
        ant_spacing_m=0.82,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF 2m / Reference (145.000 MHz)",
        band=BandType.VHF,
        freq_mhz=145.000,
        ant_spacing_m=0.78,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF Land Mobile / Ops (152.000 MHz)",
        band=BandType.VHF,
        freq_mhz=152.000,
        ant_spacing_m=0.75,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF Gov / Dispatch (155.500 MHz)",
        band=BandType.VHF,
        freq_mhz=155.500,
        ant_spacing_m=0.73,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF High Public Safety (162.500 MHz)",
        band=BandType.VHF,
        freq_mhz=162.500,
        ant_spacing_m=0.70,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF Rescue / Emergency (168.275 MHz)",
        band=BandType.VHF,
        freq_mhz=168.275,
        ant_spacing_m=0.68,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="VHF High Upper Band (172.000 MHz)",
        band=BandType.VHF,
        freq_mhz=172.000,
        ant_spacing_m=0.66,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    # --- UHF Commercial / PMR / ISM (400 - 470 MHz) ---
    FrequencyProfile(
        name="UHF Commercial TH 422 (422.200 MHz)",
        band=BandType.UHF,
        freq_mhz=422.200,
        ant_spacing_m=0.27,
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
        name="UHF PMR446 (446.00625 MHz)",
        band=BandType.UHF,
        freq_mhz=446.00625,
        ant_spacing_m=0.25,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="UHF Land Mobile / Ops (452.500 MHz)",
        band=BandType.UHF,
        freq_mhz=452.500,
        ant_spacing_m=0.25,
        gain_db=29.7,
        squelch_db=-45.0,
        vfo_bw_khz=12.5,
    ),
    FrequencyProfile(
        name="UHF Tactical / Commercial (462.5625 MHz)",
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


def load_saved_area_config(state_path: str | Path) -> Optional[AreaConfig]:
    p = Path(state_path)
    if not p.exists():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8"))
        return AreaConfig(**raw)
    except Exception:
        return None


def save_area_config(area: AreaConfig, state_path: str | Path) -> None:
    p = Path(state_path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(json.dumps(area.model_dump(mode="json"), indent=2, ensure_ascii=False), encoding="utf-8")


def load_server_config(config_path: Optional[str] = None) -> ServerAppConfig:
    path = config_path or os.environ.get("KRAKEN_DF_CONFIG")
    raw = load_yaml(path) if path else {}
    cfg = ServerAppConfig(**raw)
    if not cfg.presets:
        cfg.presets = list(DEFAULT_VHF_UHF_PRESETS)
    if not cfg.scanner.channels:
        cfg.scanner.channels = default_scan_channels()
    # Apply persisted custom operating area if saved via Web UI and not overridden in YAML
    if "area" not in raw and cfg.area_state_path:
        saved = load_saved_area_config(cfg.area_state_path)
        if saved is not None:
            cfg.area = saved
    return cfg
