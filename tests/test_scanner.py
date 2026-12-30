"""Unit and end-to-end tests for the Synchronized 3-Station VHF/UHF Auto Frequency Scanner."""

from __future__ import annotations

import asyncio

from fastapi.testclient import TestClient
import pytest

from kraken_df.models import (
    AtakTransportConfig,
    BandType,
    FusionConfig,
    ScanChannel,
    ScannerConfig,
    ScannerState,
    ServerAppConfig,
    StationTuneCommand,
)
from kraken_df.server.app import create_app
from kraken_df.server.scanner import SynchronizedScanner


@pytest.mark.asyncio
async def test_scanner_round_robin_skips_disabled_and_applies_lock_spacing() -> None:
    tuned: list[StationTuneCommand] = []

    async def on_tune(cmd: StationTuneCommand) -> None:
        tuned.append(cmd)

    cfg = ScannerConfig(
        dwell_sec=0.2,
        settle_sec=0.0,
        hold_on_signal=False,
        lock_ant_spacing_m=0.30,
        channels=[
            ScanChannel(channel_id="c1", label="VHF 145", freq_mhz=145.0, enabled=True),
            ScanChannel(channel_id="c2", label="Disabled", freq_mhz=152.0, enabled=False),
            ScanChannel(channel_id="c3", label="UHF 433", freq_mhz=433.92, enabled=True),
        ],
    )
    scanner = SynchronizedScanner(config=cfg, on_tune=on_tune)
    assert await scanner.start() is True
    try:
        await asyncio.sleep(0.55)
    finally:
        await scanner.stop()

    freqs = [c.freq_mhz for c in tuned]
    assert 145.0 in freqs
    assert 433.92 in freqs
    assert 152.0 not in freqs
    assert all(c.ant_spacing_m == pytest.approx(0.30) for c in tuned)
    assert scanner.cycles_completed >= 1


@pytest.mark.asyncio
async def test_scanner_hold_on_signal_and_settle_guard() -> None:
    tuned: list[float] = []

    async def on_tune(cmd: StationTuneCommand) -> None:
        tuned.append(cmd.freq_mhz)

    cfg = ScannerConfig(
        dwell_sec=0.25,
        settle_sec=0.12,
        hold_on_signal=True,
        hold_sec=0.6,
        max_hold_sec=1.0,
        min_hold_confidence=3.0,
        min_hold_power_db=-70.0,
        channels=[
            ScanChannel(channel_id="c1", label="VHF 145", freq_mhz=145.0, enabled=True),
            ScanChannel(channel_id="c2", label="UHF 433", freq_mhz=433.92, enabled=True),
        ],
    )
    scanner = SynchronizedScanner(config=cfg, on_tune=on_tune)
    await scanner.start()
    try:
        # Immediately during settle window -> signal should NOT trigger hold
        await asyncio.sleep(0.03)
        assert scanner.is_settling() is True
        assert scanner.notify_signal(145.0, confidence=9.0, power_db=-35.0) is False

        # After settle window -> signal SHOULD trigger HOLDING state and keep us on 145.0 MHz
        await asyncio.sleep(0.14)
        assert scanner.is_settling() is False
        assert scanner.notify_signal(145.0, confidence=9.0, power_db=-35.0) is True
        assert scanner.state == ScannerState.HOLDING
        assert scanner.current_channel().hit_count == 1

        # Wait past original dwell (0.25s) — should STILL be holding on 145.0 MHz
        await asyncio.sleep(0.25)
        assert scanner.current_channel().freq_mhz == 145.0
        assert len(tuned) == 1

        # Manual skip advances immediately to 433.92 MHz
        await scanner.step_next()
        await asyncio.sleep(0.08)
        assert len(tuned) >= 2
        assert tuned[1] == pytest.approx(433.92)
    finally:
        await scanner.stop()


def test_scanner_api_crud_and_multi_emitter_vhf_uhf_scan() -> None:
    cfg = ServerAppConfig(
        db_path=":memory:",
        fusion=FusionConfig(confirm_hits=1, smoothing_alpha=0.6),
        atak=AtakTransportConfig(
            enabled=True,
            udp_multicast_enabled=False,
            udp_unicast_enabled=False,
            tak_server_enabled=False,
        ),
        scanner=ScannerConfig(
            dwell_sec=0.25,
            settle_sec=0.0,
            hold_on_signal=False,
            channels=[
                ScanChannel(channel_id="vhf-1", label="VHF 145", freq_mhz=145.000, enabled=True),
                ScanChannel(channel_id="quiet-1", label="Quiet 168", freq_mhz=168.275, enabled=True),
                ScanChannel(channel_id="uhf-1", label="UHF 433", freq_mhz=433.920, enabled=True),
            ],
        ),
    )
    app = create_app(config=cfg)

    with TestClient(app) as client:
        # 1. Add, toggle, filter, and delete channel via REST API
        add_resp = client.post(
            "/api/v1/scanner/channels",
            json={"label": "UHF PMR", "freq_mhz": 446.006, "enabled": True},
        )
        assert add_resp.status_code == 200
        new_id = add_resp.json()["channel"]["channel_id"]
        assert add_resp.json()["channel"]["band"] == BandType.UHF.value

        patch_resp = client.patch(f"/api/v1/scanner/channels/{new_id}", json={"enabled": False})
        assert patch_resp.status_code == 200
        assert patch_resp.json()["channel"]["enabled"] is False

        flt = client.post("/api/v1/scanner/filter/vhf")
        assert flt.status_code == 200
        assert flt.json()["enabled_count"] == 2  # 145 & 168

        client.post("/api/v1/scanner/filter/all")
        del_resp = client.delete(f"/api/v1/scanner/channels/{new_id}")
        assert del_resp.status_code == 200
        assert del_resp.json()["total_count"] == 3

        # 2. Enable multi-emitter simulator (VHF 145.0 + UHF 433.92) and step across channels
        me_resp = client.post("/api/v1/simulator/multi-emitter", json={"enabled": True})
        assert me_resp.status_code == 200
        assert me_resp.json()["multi_emitter_mode"] is True

        # Step 1 -> tunes to VHF 145.000 -> emitter present -> 3 bearings -> VHF track
        client.post("/api/v1/scanner/next")
        s1 = client.post("/api/v1/simulator/step").json()
        assert s1["generated"] == 3

        # Step 2 -> tunes to 168.275 -> quiet channel -> 0 bearings
        client.post("/api/v1/scanner/next")
        s2 = client.post("/api/v1/simulator/step").json()
        assert s2["generated"] == 0

        # Step 3 -> tunes to UHF 433.920 -> emitter present -> 3 bearings -> UHF track
        client.post("/api/v1/scanner/next")
        s3 = client.post("/api/v1/simulator/step").json()
        assert s3["generated"] == 3

        tracks = client.get("/api/v1/state").json()["tracks"]
        bands = {t["band"] for t in tracks}
        assert "VHF" in bands
        assert "UHF" in bands
        assert len(tracks) == 2
