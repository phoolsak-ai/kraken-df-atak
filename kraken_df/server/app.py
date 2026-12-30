"""FastAPI Central Fusion Server for 3-Station KrakenSDR VHF/UHF DF & ATAK Integration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
from pathlib import Path
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from kraken_df.atak.datapackage import (
    DataPackageImportResult,
    extract_atak_data_package,
    extract_p12_bundle,
)
from kraken_df.atak.publisher import AtakPublisher
from kraken_df.config import THAILAND_AREA_PRESETS, load_server_config, save_area_config
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.models import (
    AreaConfig,
    AtakTransportConfig,
    BearingReport,
    FusionConfig,
    ScannerConfig,
    ServerAppConfig,
    StationMode,
    StationStatus,
    StationTuneCommand,
    TrackState,
    recommended_uca_spacing_m,
)
from kraken_df.server.scanner import SynchronizedScanner
from kraken_df.server.storage import DetectionStore
from kraken_df.simulator.engine import RFSimulator, SimEmitter

logger = logging.getLogger("kraken_df.server")
WEB_INDEX_PATH = Path(__file__).resolve().parent.parent / "web" / "index.html"


class ChannelCreateRequest(BaseModel):
    label: str
    freq_mhz: float
    ant_spacing_m: Optional[float] = None
    dwell_sec: Optional[float] = None
    gain_db: Optional[float] = None
    squelch_db: Optional[float] = None
    vfo_bw_khz: Optional[float] = None
    enabled: bool = True


class ChannelPatchRequest(BaseModel):
    label: Optional[str] = None
    freq_mhz: Optional[float] = None
    ant_spacing_m: Optional[float] = None
    dwell_sec: Optional[float] = None
    enabled: Optional[bool] = None


class SimStartRequest(BaseModel):
    freq_mhz: Optional[float] = None
    multi_emitter_mode: Optional[bool] = None


class SimMultiEmitterRequest(BaseModel):
    enabled: bool
    emitters: Optional[list[SimEmitter]] = None


class HubState:
    """Central runtime state coordinating stations, fusion tracker, ATAK publisher, scanner, and dashboards."""

    def __init__(self, config: Optional[ServerAppConfig] = None) -> None:
        self.config = config or load_server_config()
        self.area: AreaConfig = self.config.area
        self.tracker = FusionTracker(self.config.fusion)
        self.last_datapackage_info: Optional[dict[str, Any]] = None

        # Auto-extract ATAK Data Package (.zip / .p12) on startup if configured in server.yaml
        self._autoload_startup_datapackage()

        self.atak = AtakPublisher(self.config.atak)
        self.store = DetectionStore(self.config.db_path)

        self.active_freq_mhz: float = (
            self.config.presets[0].freq_mhz if self.config.presets else 145.000
        )
        self.active_ant_spacing_m: float = (
            self.config.presets[0].ant_spacing_m
            if self.config.presets
            else recommended_uca_spacing_m(145.000)
        )

        self.station_sockets: dict[str, WebSocket] = {}
        self.dashboard_sockets: set[WebSocket] = set()
        self.simulator = RFSimulator(on_bearing=self.handle_bearing, area=self.area)
        self.scanner = SynchronizedScanner(
            config=self.config.scanner,
            on_tune=self._scanner_tune,
            on_state_change=self.broadcast_dashboard_state,
        )
        self._maintenance_task: Optional[asyncio.Task[None]] = None

    def _autoload_startup_datapackage(self) -> None:
        dp_path_str = self.config.atak.tak_server_data_package
        if not dp_path_str:
            return
        dp_path = Path(dp_path_str)
        if not dp_path.exists():
            logger.warning("Configured tak_server_data_package not found: %s", dp_path)
            return
        try:
            raw = dp_path.read_bytes()
            if dp_path.suffix.lower() == ".zip":
                res = extract_atak_data_package(
                    raw,
                    output_dir=self.config.atak.tak_certs_dir,
                    password_override=self.config.atak.tak_server_p12_password,
                )
            else:
                res = extract_p12_bundle(
                    raw,
                    output_dir=self.config.atak.tak_certs_dir,
                    password=self.config.atak.tak_server_p12_password,
                    host=self.config.atak.tak_server_host,
                    port=self.config.atak.tak_server_port,
                    use_tls=self.config.atak.tak_server_use_tls,
                )
            self._apply_datapackage_to_config(self.config.atak, res, enable_tak=True)
            self.last_datapackage_info = res.to_dict()
            logger.info("Auto-loaded TAK Data Package from %s -> %s:%s", dp_path, res.host, res.port)
        except Exception as exc:
            logger.error("Failed auto-loading TAK Data Package %s: %s", dp_path, exc)

    @staticmethod
    def _apply_datapackage_to_config(
        cfg: AtakTransportConfig,
        res: DataPackageImportResult,
        enable_tak: bool = True,
    ) -> AtakTransportConfig:
        if res.host:
            cfg.tak_server_host = res.host
        if res.port:
            cfg.tak_server_port = res.port
        cfg.tak_server_use_tls = res.use_tls
        if res.ca_cert_path:
            cfg.tak_server_ca_cert = res.ca_cert_path
        if res.client_cert_path:
            cfg.tak_server_client_cert = res.client_cert_path
        if res.client_key_path:
            cfg.tak_server_client_key = res.client_key_path
        if enable_tak and cfg.tak_server_host:
            cfg.tak_server_enabled = True
        return cfg

    async def start(self) -> None:
        self._maintenance_task = asyncio.create_task(self._maintenance_loop())

    async def stop(self) -> None:
        await self.scanner.stop()
        await self.simulator.stop()
        if self._maintenance_task:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
        await self.atak.close()
        self.store.close()

    async def _scanner_tune(self, cmd: StationTuneCommand) -> dict[str, Any]:
        return await self.broadcast_tune(cmd, from_scanner=True)

    async def _maintenance_loop(self) -> None:
        while True:
            try:
                self.tracker.prune_stale()
                await self.broadcast_dashboard_state()
            except asyncio.CancelledError:
                break
            except Exception as exc:
                logger.warning("Maintenance loop error: %s", exc)
            await asyncio.sleep(2.0)

    async def handle_bearing(self, report: BearingReport) -> Optional[dict[str, Any]]:
        """Process incoming BearingReport from a KrakenSDR node, fuse, notify scanner, publish to ATAK."""
        # During synchronized scanning, ignore stale bearings left over from a previous frequency hop
        if self.scanner.running and (
            abs(report.freq_mhz - self.active_freq_mhz) > self.tracker.config.freq_tolerance_mhz
        ):
            return None

        track = self.tracker.ingest_bearing(report)

        station = self.tracker.stations.get(report.station_id)
        if station is not None:
            await self.atak.publish_station(station)

        if self.scanner.running:
            self.scanner.notify_signal(
                freq_mhz=report.freq_mhz,
                confidence=report.confidence,
                power_db=report.power_db,
                freq_tolerance_mhz=self.tracker.config.freq_tolerance_mhz,
            )

        if track is not None:
            if track.state == TrackState.CONFIRMED:
                self.store.record_track(track)
                await self.atak.publish_track(track)

        await self.broadcast_dashboard_state()
        return track.model_dump(mode="json") if track else None

    async def broadcast_tune(
        self, cmd: StationTuneCommand, from_scanner: bool = False
    ) -> dict[str, Any]:
        """Broadcast synchronized VHF/UHF frequency & UCA spacing command to all Edge stations."""
        if not from_scanner and self.scanner.running:
            await self.scanner.stop()

        if cmd.ant_spacing_m is None:
            cmd.ant_spacing_m = recommended_uca_spacing_m(cmd.freq_mhz)

        self.active_freq_mhz = cmd.freq_mhz
        self.active_ant_spacing_m = cmd.ant_spacing_m

        # Update simulator if running or ready
        self.simulator.set_tuned_frequency(cmd.freq_mhz, cmd.ant_spacing_m)

        pushed_to: list[str] = []
        payload = cmd.model_dump(mode="json")
        for st_id, ws in list(self.station_sockets.items()):
            if cmd.target_stations and st_id not in cmd.target_stations:
                continue
            try:
                await ws.send_json(payload)
                pushed_to.append(st_id)
            except Exception:
                self.station_sockets.pop(st_id, None)
                self.tracker.set_station_ws_connected(st_id, False)

        await self.broadcast_dashboard_state()
        return {
            "status": "ok",
            "freq_mhz": cmd.freq_mhz,
            "ant_spacing_m": cmd.ant_spacing_m,
            "pushed_to_stations": pushed_to,
            "simulator_synced": True,
        }

    def snapshot(self) -> dict[str, Any]:
        return {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "active_freq_mhz": self.active_freq_mhz,
            "active_ant_spacing_m": self.active_ant_spacing_m,
            "area": self.area.model_dump(mode="json"),
            "area_presets": [a.model_dump(mode="json") for a in THAILAND_AREA_PRESETS],
            "stations": [s.model_dump(mode="json") for s in self.tracker.stations.values()],
            "tracks": [t.model_dump(mode="json") for t in self.tracker.tracks.values()],
            "presets": [p.model_dump(mode="json") for p in self.config.presets],
            "fusion_config": self.tracker.config.model_dump(mode="json"),
            "atak_config": self.atak.config.model_dump(mode="json"),
            "atak_status": self.atak.status_summary(),
            "datapackage_info": self.last_datapackage_info,
            "recent_cot": list(self.atak.recent_cot)[:12],
            "scanner": self.scanner.state_dict(),
            "simulator": self.simulator.state_dict(),
        }

    async def broadcast_dashboard_state(self) -> None:
        if not self.dashboard_sockets:
            return
        data = self.snapshot()
        dead: list[WebSocket] = []
        for ws in list(self.dashboard_sockets):
            try:
                await ws.send_json(data)
            except Exception:
                dead.append(ws)
        for ws in dead:
            self.dashboard_sockets.discard(ws)


def create_app(config: Optional[ServerAppConfig] = None) -> FastAPI:
    hub = HubState(config=config)

    @asynccontextmanager
    async def lifespan(application: FastAPI):
        await hub.start()
        try:
            yield
        finally:
            await hub.stop()

    application = FastAPI(
        title="KrakenSDR 3-Station VHF/UHF DF & ATAK Fusion Server",
        version="0.1.0",
        lifespan=lifespan,
    )
    application.state.hub = hub

    @application.get("/", response_class=HTMLResponse)
    async def index() -> HTMLResponse:
        if not WEB_INDEX_PATH.exists():
            return HTMLResponse("<h1>KrakenSDR DF Server Running (Web UI not found)</h1>")
        return HTMLResponse(WEB_INDEX_PATH.read_text(encoding="utf-8"))

    @application.get("/api/v1/health")
    async def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "stations": len(hub.tracker.stations),
            "tracks": len(hub.tracker.tracks),
            "atak_packets_sent": hub.atak.packets_sent,
        }

    @application.get("/api/v1/state")
    async def get_state() -> dict[str, Any]:
        return hub.snapshot()

    @application.post("/api/v1/bearings")
    async def post_bearing(report: BearingReport) -> dict[str, Any]:
        track = await hub.handle_bearing(report)
        return {"accepted": True, "track": track}

    @application.post("/api/v1/tune")
    async def tune_stations(cmd: StationTuneCommand) -> dict[str, Any]:
        return await hub.broadcast_tune(cmd)

    @application.get("/api/v1/fusion/config")
    async def get_fusion_config() -> FusionConfig:
        return hub.tracker.config

    @application.put("/api/v1/fusion/config")
    async def update_fusion_config(cfg: FusionConfig) -> FusionConfig:
        hub.tracker.update_config(cfg)
        await hub.broadcast_dashboard_state()
        return cfg

    @application.get("/api/v1/atak/config")
    async def get_atak_config() -> AtakTransportConfig:
        return hub.atak.config

    @application.put("/api/v1/atak/config")
    async def update_atak_config(cfg: AtakTransportConfig) -> dict[str, Any]:
        await hub.atak.update_config(cfg)
        await hub.broadcast_dashboard_state()
        return {"config": hub.atak.config.model_dump(mode="json"), "status": hub.atak.status_summary()}

    @application.post("/api/v1/atak/datapackage")
    async def upload_atak_datapackage(
        file: UploadFile = File(...),
        password: Optional[str] = Form(default=None),
        auto_enable: bool = Form(default=True),
    ) -> dict[str, Any]:
        """Upload an ATAK Data Package (.zip) from Official TAK Server, OpenTAKServer, or FreeTAKServer."""
        raw = await file.read()
        if not raw:
            raise HTTPException(status_code=400, detail="Empty file uploaded")
        pwd = password.strip() if password and password.strip() else None
        try:
            res = extract_atak_data_package(
                raw,
                output_dir=hub.atak.config.tak_certs_dir,
                password_override=pwd,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        updated_cfg = hub.atak.config.model_copy(deep=True)
        hub._apply_datapackage_to_config(updated_cfg, res, enable_tak=auto_enable)
        await hub.atak.update_config(updated_cfg)
        hub.last_datapackage_info = res.to_dict()
        await hub.broadcast_dashboard_state()
        return {
            "imported": res.to_dict(),
            "config": hub.atak.config.model_dump(mode="json"),
            "status": hub.atak.status_summary(),
        }

    @application.post("/api/v1/atak/p12")
    async def upload_atak_p12(
        client_p12: UploadFile = File(...),
        ca_file: Optional[UploadFile] = File(default=None),
        password: Optional[str] = Form(default=None),
        ca_password: Optional[str] = Form(default=None),
        host: Optional[str] = Form(default=None),
        port: Optional[int] = Form(default=None),
        use_tls: bool = Form(default=True),
        auto_enable: bool = Form(default=True),
    ) -> dict[str, Any]:
        """Upload a standalone client .p12/.pfx certificate (and optional CA .p12/.pem) for mTLS."""
        client_bytes = await client_p12.read()
        if not client_bytes:
            raise HTTPException(status_code=400, detail="Empty client .p12 uploaded")
        ca_bytes = await ca_file.read() if ca_file is not None else None
        pwd = password.strip() if password and password.strip() else None
        ca_pwd = ca_password.strip() if ca_password and ca_password.strip() else None
        host_val = host.strip() if host and host.strip() else None

        try:
            res = extract_p12_bundle(
                client_p12_bytes=client_bytes,
                output_dir=hub.atak.config.tak_certs_dir,
                password=pwd,
                ca_bytes=ca_bytes if ca_bytes else None,
                ca_filename=ca_file.filename if ca_file else None,
                ca_password=ca_pwd,
                host=host_val,
                port=port,
                use_tls=use_tls,
            )
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))

        updated_cfg = hub.atak.config.model_copy(deep=True)
        hub._apply_datapackage_to_config(updated_cfg, res, enable_tak=auto_enable)
        await hub.atak.update_config(updated_cfg)
        hub.last_datapackage_info = res.to_dict()
        await hub.broadcast_dashboard_state()
        return {
            "imported": res.to_dict(),
            "config": hub.atak.config.model_dump(mode="json"),
            "status": hub.atak.status_summary(),
        }

    @application.get("/api/v1/area")
    async def get_area_config() -> dict[str, Any]:
        return {
            "area": hub.area.model_dump(mode="json"),
            "area_presets": [a.model_dump(mode="json") for a in THAILAND_AREA_PRESETS],
        }

    @application.put("/api/v1/area")
    async def update_area_config(area: AreaConfig) -> dict[str, Any]:
        hub.area = area
        hub.config.area = area
        if hub.config.area_state_path and hub.config.db_path != ":memory:":
            save_area_config(area, hub.config.area_state_path)
        hub.simulator.recenter_area(area)
        hub.tracker.clear_tracks()
        await hub.broadcast_dashboard_state()
        return {
            "area": hub.area.model_dump(mode="json"),
            "simulator": hub.simulator.state_dict(),
        }

    @application.post("/api/v1/atak/test")
    async def send_atak_test() -> dict[str, Any]:
        """Publish all active stations and tracks immediately to ATAK for connectivity verification."""
        for st in hub.tracker.stations.values():
            await hub.atak.publish_station(st, force=True)
        for trk in hub.tracker.tracks.values():
            await hub.atak.publish_track(trk, force=True)
        if not hub.tracker.stations and not hub.tracker.tracks:
            test_station = StationStatus(
                station_id="ping",
                callsign="KRAKEN-DF-TEST",
                lat=hub.area.center_lat,
                lon=hub.area.center_lon,
                freq_mhz=hub.active_freq_mhz,
            )
            await hub.atak.publish_station(test_station, force=True)
        await hub.broadcast_dashboard_state()
        return hub.atak.status_summary()

    @application.delete("/api/v1/tracks")
    async def clear_tracks() -> dict[str, str]:
        hub.tracker.clear_tracks()
        await hub.broadcast_dashboard_state()
        return {"status": "cleared"}

    @application.get("/api/v1/history")
    async def get_history(limit: int = 100) -> list[dict[str, Any]]:
        return hub.store.recent_fixes(limit=min(max(limit, 1), 1000))

    @application.get("/api/v1/export.geojson")
    async def export_geojson(limit: int = 500) -> JSONResponse:
        return JSONResponse(
            content=hub.store.export_geojson(limit=min(max(limit, 1), 5000)),
            headers={"Content-Disposition": 'attachment; filename="kraken_df_targets.geojson"'},
        )

    # --- Auto Frequency Scanner / Hopping List Endpoints ---
    @application.get("/api/v1/scanner")
    async def get_scanner_state() -> dict[str, Any]:
        return hub.scanner.state_dict()

    @application.post("/api/v1/scanner/start")
    async def start_scanner() -> dict[str, Any]:
        ok = await hub.scanner.start()
        if not ok:
            raise HTTPException(status_code=400, detail="No enabled channels in hopping list")
        return hub.scanner.state_dict()

    @application.post("/api/v1/scanner/stop")
    async def stop_scanner() -> dict[str, Any]:
        await hub.scanner.stop()
        return hub.scanner.state_dict()

    @application.post("/api/v1/scanner/next")
    async def skip_scanner_channel() -> dict[str, Any]:
        await hub.scanner.step_next()
        return hub.scanner.state_dict()

    @application.put("/api/v1/scanner/config")
    async def update_scanner_config(cfg: ScannerConfig) -> dict[str, Any]:
        hub.scanner.update_config(cfg)
        await hub.broadcast_dashboard_state()
        return hub.scanner.state_dict()

    @application.post("/api/v1/scanner/channels")
    async def add_scanner_channel(req: ChannelCreateRequest) -> dict[str, Any]:
        ch = hub.scanner.add_channel(
            label=req.label,
            freq_mhz=req.freq_mhz,
            ant_spacing_m=req.ant_spacing_m,
            dwell_sec=req.dwell_sec,
            gain_db=req.gain_db,
            squelch_db=req.squelch_db,
            vfo_bw_khz=req.vfo_bw_khz,
            enabled=req.enabled,
        )
        await hub.broadcast_dashboard_state()
        return {"channel": ch.model_dump(mode="json"), "scanner": hub.scanner.state_dict()}

    @application.patch("/api/v1/scanner/channels/{channel_id}")
    async def patch_scanner_channel(channel_id: str, req: ChannelPatchRequest) -> dict[str, Any]:
        updated = hub.scanner.update_channel(channel_id, req.model_dump(exclude_unset=True))
        if updated is None:
            raise HTTPException(status_code=404, detail="Channel not found")
        await hub.broadcast_dashboard_state()
        return {"channel": updated.model_dump(mode="json"), "scanner": hub.scanner.state_dict()}

    @application.delete("/api/v1/scanner/channels/{channel_id}")
    async def delete_scanner_channel(channel_id: str) -> dict[str, Any]:
        if not hub.scanner.remove_channel(channel_id):
            raise HTTPException(status_code=404, detail="Channel not found")
        await hub.broadcast_dashboard_state()
        return hub.scanner.state_dict()

    @application.post("/api/v1/scanner/filter/{band_mode}")
    async def filter_scanner_band(band_mode: str) -> dict[str, Any]:
        if band_mode.lower() not in {"all", "vhf", "uhf"}:
            raise HTTPException(status_code=400, detail="band_mode must be all, vhf, or uhf")
        hub.scanner.apply_band_filter(band_mode)
        await hub.broadcast_dashboard_state()
        return hub.scanner.state_dict()

    # --- Built-in 3-Station Simulator Endpoints ---
    @application.post("/api/v1/simulator/start")
    async def start_simulator(req: Optional[SimStartRequest] = None) -> dict[str, Any]:
        if req and req.multi_emitter_mode is not None:
            hub.simulator.set_multi_emitter_mode(req.multi_emitter_mode)
        if req and req.freq_mhz:
            hub.simulator.set_tuned_frequency(req.freq_mhz)
            hub.active_freq_mhz = req.freq_mhz
        hub.simulator.start()
        await hub.broadcast_dashboard_state()
        return hub.simulator.state_dict()

    @application.post("/api/v1/simulator/stop")
    async def stop_simulator() -> dict[str, Any]:
        await hub.simulator.stop()
        await hub.broadcast_dashboard_state()
        return hub.simulator.state_dict()

    @application.post("/api/v1/simulator/multi-emitter")
    async def set_simulator_multi_emitter(req: SimMultiEmitterRequest) -> dict[str, Any]:
        hub.simulator.set_multi_emitter_mode(req.enabled, req.emitters)
        await hub.broadcast_dashboard_state()
        return hub.simulator.state_dict()

    @application.post("/api/v1/simulator/emitter")
    async def set_simulator_emitter(emitter: SimEmitter) -> dict[str, Any]:
        hub.simulator.update_emitter(emitter)
        hub.active_freq_mhz = emitter.freq_mhz
        hub.active_ant_spacing_m = recommended_uca_spacing_m(emitter.freq_mhz)
        if hub.simulator.running:
            await hub.simulator.step_once()
        await hub.broadcast_dashboard_state()
        return hub.simulator.state_dict()

    @application.post("/api/v1/simulator/step")
    async def step_simulator() -> dict[str, Any]:
        reports = await hub.simulator.step_once()
        return {"generated": len(reports), "tracks": [t.model_dump(mode="json") for t in hub.tracker.tracks.values()]}

    # --- Station WebSocket (Edge Agents connect here) ---
    @application.websocket("/ws/station/{station_id}")
    async def ws_station(websocket: WebSocket, station_id: str) -> None:
        await websocket.accept()
        hub.station_sockets[station_id] = websocket
        hub.tracker.set_station_ws_connected(station_id, True)
        try:
            while True:
                raw = await websocket.receive_text()
                msg = json.loads(raw)
                msg_type = msg.get("type")
                if msg_type == "hello":
                    st = StationStatus(
                        station_id=station_id,
                        callsign=msg.get("callsign", station_id.upper()),
                        mode=StationMode(msg.get("mode", "fixed")),
                        online=True,
                        lat=float(msg.get("lat", hub.area.center_lat)),
                        lon=float(msg.get("lon", hub.area.center_lon)),
                        alt_m=float(msg.get("alt_m", 0.0)),
                        heading_deg=float(msg.get("heading_deg", 0.0)),
                        freq_mhz=hub.active_freq_mhz,
                        ant_spacing_m=float(msg.get("ant_spacing_m", hub.active_ant_spacing_m)),
                        ws_connected=True,
                        gps_fix=bool(msg.get("gps_fix", False)),
                        time_source=str(msg.get("time_source", "UNKNOWN")),
                    )
                    hub.tracker.register_station(st)
                    await hub.atak.publish_station(st, force=True)
                    await hub.broadcast_dashboard_state()
                elif msg_type == "time_sync_req":
                    t2_ms = datetime.now(timezone.utc).timestamp() * 1000.0
                    t3_ms = datetime.now(timezone.utc).timestamp() * 1000.0
                    await websocket.send_json(
                        {
                            "type": "time_sync_res",
                            "t1_ms": float(msg.get("t1_ms", t2_ms)),
                            "t2_ms": t2_ms,
                            "t3_ms": t3_ms,
                        }
                    )
                elif msg_type == "time_sync_report":
                    hub.tracker.update_station_timesync(
                        station_id=station_id,
                        clock_offset_ms=float(msg.get("clock_offset_ms", 0.0)),
                        rtt_ms=float(msg["rtt_ms"]) if msg.get("rtt_ms") is not None else None,
                        time_source=msg.get("time_source"),
                        gps_fix=msg.get("gps_fix"),
                    )
                    await hub.broadcast_dashboard_state()
                elif msg_type == "bearing" and isinstance(msg.get("data"), dict):
                    report = BearingReport(**msg["data"])
                    await hub.handle_bearing(report)
                elif msg_type == "tune_ack":
                    logger.info("Station %s tune ack: %s", station_id, msg)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("Station WS %s error: %s", station_id, exc)
        finally:
            hub.station_sockets.pop(station_id, None)
            hub.tracker.set_station_ws_connected(station_id, False)
            await hub.broadcast_dashboard_state()

    # --- Dashboard WebSocket (Live tactical map feed) ---
    @application.websocket("/ws/dashboard")
    async def ws_dashboard(websocket: WebSocket) -> None:
        await websocket.accept()
        hub.dashboard_sockets.add(websocket)
        try:
            await websocket.send_json(hub.snapshot())
            while True:
                # Keepalive / ignore client pings
                await websocket.receive_text()
        except WebSocketDisconnect:
            pass
        finally:
            hub.dashboard_sockets.discard(websocket)

    return application


app = create_app()
