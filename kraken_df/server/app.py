"""FastAPI Central Fusion Server for 3-Station KrakenSDR VHF/UHF DF & ATAK Integration."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import logging
import os
from pathlib import Path
import secrets
import tempfile
from typing import Any, Optional

from fastapi import FastAPI, File, Form, HTTPException, Request, Response, UploadFile, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse
from pydantic import BaseModel

from kraken_df.atak.datapackage import (
    DataPackageImportResult,
    extract_atak_data_package,
    extract_p12_bundle,
)
from kraken_df.atak.publisher import AtakPublisher
from kraken_df.config import THAILAND_AREA_PRESETS, load_server_config, save_area_config
from kraken_df.fusion.geo import initial_bearing_deg, wrap_angle_180
from kraken_df.fusion.heatmap import compute_likelihood_heatmap
from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.fusion.planner import (
    analyze_deployment_plan,
    build_default_triangle_plan,
    build_deployment_kmz,
    build_deployment_station_bundle_zip,
    evaluate_point_geometry,
)
from kraken_df.fusion.terrain import TerrainElevationProvider, compute_station_terrain_profile
from kraken_df.fusion.tracker import FusionTracker
from kraken_df.models import (
    AlertChannelConfig,
    AreaConfig,
    AtakTransportConfig,
    BearingReport,
    DeploymentPlan,
    FusionConfig,
    ScannerConfig,
    ServerAppConfig,
    StationCalibrateCommand,
    StationMode,
    StationStatus,
    StationTuneCommand,
    TrackState,
    recommended_uca_spacing_m,
)
from kraken_df.server.alerts import AlertEngine
from kraken_df.server.mission import MissionManager, build_kml_document, build_kmz_bytes
from kraken_df.server.scanner import SynchronizedScanner
from kraken_df.server.storage import DetectionStore
from kraken_df.server.tiles import OfflineTileServer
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
    single_station_drive: Optional[bool] = None


class SimMultiEmitterRequest(BaseModel):
    enabled: bool
    emitters: Optional[list[SimEmitter]] = None


class SingleStationConfigRequest(BaseModel):
    enabled: bool
    min_spacing_m: Optional[float] = None
    window_sec: Optional[float] = None
    max_points: Optional[int] = None


class SingleStationPinRequest(BaseModel):
    station_id: Optional[str] = None


class CalibrateRequest(BaseModel):
    ref_lat: float
    ref_lon: float
    station_ids: Optional[list[str]] = None
    apply: bool = True
    persist: bool = True


class WatchlistCreateRequest(BaseModel):
    label: str
    freq_mhz: float
    tolerance_mhz: float = 0.05
    cot_type: str = "a-h-G-E-S"
    priority: str = "high"
    enabled: bool = True


class GeofenceCreateRequest(BaseModel):
    name: str
    polygon: list[tuple[float, float]]
    cot_type: str = "a-h-G-E-S"
    enabled: bool = True


class MissionStartRequest(BaseModel):
    name: Optional[str] = None


class PlannerAutoTriangleRequest(BaseModel):
    center_lat: Optional[float] = None
    center_lon: Optional[float] = None
    baseline_km: Optional[float] = None
    freq_mhz: float = 145.000
    antenna_height_m: float = 10.0


class PlannerProbeRequest(BaseModel):
    lat: float
    lon: float


class PlannerTerrainProfileRequest(BaseModel):
    lat: float
    lon: float
    num_samples: int = 40


class HubState:
    """Central runtime state coordinating stations, fusion tracker, ATAK, scanner, alerts, missions, and tiles."""

    def __init__(self, config: Optional[ServerAppConfig] = None) -> None:
        self.config = config or load_server_config()
        self.area: AreaConfig = self.config.area
        self.tracker = FusionTracker(self.config.fusion)
        self.last_datapackage_info: Optional[dict[str, Any]] = None
        self.deployment_plan: DeploymentPlan = self._load_deployment_plan()

        # Auto-extract ATAK Data Package (.zip / .p12) on startup if configured in server.yaml
        self._autoload_startup_datapackage()

        self.atak = AtakPublisher(self.config.atak)
        self.store = DetectionStore(self.config.db_path)
        self.alerts = AlertEngine(
            config=self.config.alerts,
            watchlist=self.config.watchlist,
            geofences=self.config.geofences,
        )
        self.missions = MissionManager(
            missions_dir=self.config.missions_dir,
            persist=(self.config.db_path != ":memory:"),
        )
        self.tiles = OfflineTileServer(
            mbtiles_path=self.config.offline_mbtiles_path,
            cache_dir=self.config.tile_cache_dir,
            allow_online_fetch=True,
        )
        self.terrain = TerrainElevationProvider(
            srtm_dir=self.config.srtm_dir,
            cache_path=self.config.elevation_cache_path,
            allow_online=True,
        )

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

    def _load_deployment_plan(self) -> DeploymentPlan:
        p = Path(self.config.plan_state_path)
        if p.exists():
            try:
                return DeploymentPlan(**json.loads(p.read_text(encoding="utf-8")))
            except Exception as exc:
                logger.warning("Failed loading saved deployment plan %s: %s", p, exc)
        return build_default_triangle_plan(self.area)

    def save_deployment_plan(self, plan: DeploymentPlan) -> DeploymentPlan:
        self.deployment_plan = plan
        if self.config.db_path != ":memory:":
            try:
                p = Path(self.config.plan_state_path)
                p.parent.mkdir(parents=True, exist_ok=True)
                p.write_text(json.dumps(plan.model_dump(mode="json"), indent=2, ensure_ascii=False), encoding="utf-8")
            except Exception as exc:
                logger.warning("Failed saving deployment plan: %s", exc)
        return plan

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
        if self.missions.recording:
            self.missions.stop_recording()
        if self._maintenance_task:
            self._maintenance_task.cancel()
            try:
                await self._maintenance_task
            except asyncio.CancelledError:
                pass
        await self.atak.close()
        await self.alerts.close()
        await self.tiles.close()
        await self.terrain.close()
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
        """Process incoming BearingReport: fuse, evaluate alerts, record mission, publish to ATAK."""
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

        new_alerts = []
        if track is not None:
            if track.state == TrackState.CONFIRMED:
                track, new_alerts = self.alerts.evaluate_track(track)
                self.tracker.tracks[track.track_id] = track
                self.store.record_track(track)
                await self.atak.publish_track(track, force=bool(new_alerts))
                if new_alerts:
                    await self.alerts.dispatch_notifications(new_alerts)

        if self.missions.recording:
            self.missions.record_frame(
                stations=list(self.tracker.stations.values()),
                tracks=list(self.tracker.tracks.values()),
                alerts=new_alerts,
                force=bool(new_alerts),
            )

        await self.broadcast_dashboard_state()
        return track.model_dump(mode="json") if track else None

    async def calibrate_stations(self, req: CalibrateRequest) -> dict[str, Any]:
        """Compute antenna cal_offset_deg for each active station against a known reference point."""
        results: list[dict[str, Any]] = []
        for st_id, st in self.tracker.stations.items():
            if req.station_ids and st_id not in req.station_ids:
                continue
            if st.last_bearing_deg is None:
                results.append(
                    {
                        "station_id": st_id,
                        "callsign": st.callsign,
                        "status": "skipped",
                        "reason": "No recent bearing measurement",
                    }
                )
                continue

            expected = initial_bearing_deg(st.lat, st.lon, req.ref_lat, req.ref_lon)
            delta = wrap_angle_180(expected - st.last_bearing_deg)
            new_offset = round(wrap_angle_180(st.cal_offset_deg + delta), 2)
            pushed_ws = False

            if req.apply:
                st.cal_offset_deg = new_offset
                ws = self.station_sockets.get(st_id)
                if ws is not None:
                    try:
                        cmd = StationCalibrateCommand(
                            cal_offset_deg=new_offset,
                            persist=req.persist,
                        )
                        await ws.send_json(cmd.model_dump(mode="json"))
                        pushed_ws = True
                    except Exception:
                        pass

            results.append(
                {
                    "station_id": st_id,
                    "callsign": st.callsign,
                    "status": "applied" if req.apply else "preview",
                    "measured_bearing_deg": round(st.last_bearing_deg, 2),
                    "expected_bearing_deg": round(expected, 2),
                    "delta_deg": round(delta, 2),
                    "new_cal_offset_deg": new_offset,
                    "pushed_to_edge_ws": pushed_ws,
                }
            )

        if req.apply:
            await self.broadcast_dashboard_state()

        return {
            "ref_lat": req.ref_lat,
            "ref_lon": req.ref_lon,
            "ref_mgrs": wgs84_to_mgrs(req.ref_lat, req.ref_lon),
            "applied": req.apply,
            "stations": results,
        }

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
            "vantage_snapshots": [
                v.model_dump(mode="json") for v in self.tracker.get_vantage_snapshots()
            ],
            "presets": [p.model_dump(mode="json") for p in self.config.presets],
            "fusion_config": self.tracker.config.model_dump(mode="json"),
            "atak_config": self.atak.config.model_dump(mode="json"),
            "atak_status": self.atak.status_summary(),
            "datapackage_info": self.last_datapackage_info,
            "recent_cot": list(self.atak.recent_cot)[:12],
            "scanner": self.scanner.state_dict(),
            "alerts": self.alerts.state_dict(),
            "missions": self.missions.status_dict(),
            "tiles": self.tiles.status_dict(),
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
        version="0.2.0",
        lifespan=lifespan,
    )
    application.state.hub = hub

    def _effective_api_token() -> Optional[str]:
        tok = hub.config.api_token or os.environ.get("KRAKEN_DF_API_TOKEN")
        return tok.strip() if tok and tok.strip() else None

    def _is_token_valid(candidate: Optional[str]) -> bool:
        expected = _effective_api_token()
        if not expected:
            return True
        if not candidate:
            return False
        return secrets.compare_digest(candidate.strip(), expected)

    def _extract_request_token(headers: Any, query_params: Any) -> Optional[str]:
        auth = headers.get("authorization") or ""
        if auth.lower().startswith("bearer "):
            return auth[7:].strip()
        if headers.get("x-api-key"):
            return str(headers.get("x-api-key")).strip()
        if query_params.get("token"):
            return str(query_params.get("token")).strip()
        return None

    @application.middleware("http")
    async def api_token_middleware(request: Request, call_next):
        if _effective_api_token() and request.url.path.startswith("/api/v1/"):
            if request.url.path != "/api/v1/health":
                tok = _extract_request_token(request.headers, request.query_params)
                if not _is_token_valid(tok):
                    return JSONResponse(
                        status_code=401,
                        content={"detail": "Unauthorized — provide Bearer token, X-API-Key, or ?token="},
                    )
        return await call_next(request)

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

    # --- Built-in 3-Station & 1-Kraken Drive Simulator Endpoints ---
    @application.post("/api/v1/simulator/start")
    async def start_simulator(req: Optional[SimStartRequest] = None) -> dict[str, Any]:
        if req and req.single_station_drive is not None:
            if hub.simulator.single_station_drive != req.single_station_drive:
                hub.tracker.clear_tracks()
                hub.tracker.stations.clear()
            hub.simulator.set_single_station_drive(req.single_station_drive)
            if req.single_station_drive:
                hub.tracker.config.single_station_mode = True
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

    # --- 1-Kraken Mobile / Multi-Point Synthetic Baseline Mode ---
    @application.get("/api/v1/single-station")
    async def get_single_station_state() -> dict[str, Any]:
        cfg = hub.tracker.config
        return {
            "enabled": cfg.single_station_mode,
            "min_spacing_m": cfg.single_station_min_spacing_m,
            "window_sec": cfg.single_station_window_sec,
            "max_points": cfg.single_station_max_points,
            "snapshots": [v.model_dump(mode="json") for v in hub.tracker.get_vantage_snapshots()],
        }

    @application.put("/api/v1/single-station")
    async def update_single_station_config(req: SingleStationConfigRequest) -> dict[str, Any]:
        cfg = hub.tracker.config
        cfg.single_station_mode = req.enabled
        if req.min_spacing_m is not None:
            cfg.single_station_min_spacing_m = max(20.0, min(5000.0, float(req.min_spacing_m)))
        if req.window_sec is not None:
            cfg.single_station_window_sec = max(15.0, min(1800.0, float(req.window_sec)))
        if req.max_points is not None:
            cfg.single_station_max_points = max(2, min(30, int(req.max_points)))
        await hub.broadcast_dashboard_state()
        return {
            "enabled": cfg.single_station_mode,
            "min_spacing_m": cfg.single_station_min_spacing_m,
            "window_sec": cfg.single_station_window_sec,
            "max_points": cfg.single_station_max_points,
            "snapshots": [v.model_dump(mode="json") for v in hub.tracker.get_vantage_snapshots()],
        }

    @application.post("/api/v1/single-station/pin")
    async def pin_single_station_vantage(req: Optional[SingleStationPinRequest] = None) -> dict[str, Any]:
        hub.tracker.config.single_station_mode = True
        snaps = hub.tracker.pin_current_vantage(station_id=req.station_id if req else None)
        await hub.broadcast_dashboard_state()
        return {"count": len(snaps), "snapshots": [v.model_dump(mode="json") for v in snaps]}

    @application.post("/api/v1/single-station/clear")
    async def clear_single_station_vantage() -> dict[str, Any]:
        cleared = hub.tracker.clear_vantage_snapshots()
        await hub.broadcast_dashboard_state()
        return {"cleared": cleared, "snapshots": []}

    # --- 2D Likelihood Heatmap Endpoint ---
    @application.get("/api/v1/heatmap")
    async def get_heatmap(
        grid_size: int = 34,
        span_km: Optional[float] = None,
        freq_mhz: Optional[float] = None,
    ) -> dict[str, Any]:
        reports = hub.tracker.get_active_bearings(freq_mhz=freq_mhz)
        center = (hub.area.center_lat, hub.area.center_lon) if len(reports) < 2 else None
        return compute_likelihood_heatmap(
            reports=reports,
            grid_size=grid_size,
            span_km=span_km,
            center_hint=center,
        )

    # --- 1-Click Field Calibration Wizard ---
    @application.post("/api/v1/calibrate")
    async def calibrate_stations(req: CalibrateRequest) -> dict[str, Any]:
        return await hub.calibrate_stations(req)

    # --- Watchlist, Geofence & Alert Channels ---
    @application.get("/api/v1/alerts")
    async def get_alerts_state() -> dict[str, Any]:
        return hub.alerts.state_dict()

    @application.put("/api/v1/alerts/config")
    async def update_alerts_config(cfg: AlertChannelConfig) -> dict[str, Any]:
        # Preserve existing telegram_bot_token if masked/empty in UI update
        if (
            cfg.telegram_bot_token
            and ("..." in cfg.telegram_bot_token or cfg.telegram_bot_token == "***")
            and hub.alerts.config.telegram_bot_token
        ):
            cfg.telegram_bot_token = hub.alerts.config.telegram_bot_token
        hub.alerts.update_config(cfg)
        await hub.broadcast_dashboard_state()
        return hub.alerts.state_dict()

    @application.post("/api/v1/alerts/watchlist")
    async def add_watchlist_entry(req: WatchlistCreateRequest) -> dict[str, Any]:
        entry = hub.alerts.add_watchlist(
            label=req.label,
            freq_mhz=req.freq_mhz,
            tolerance_mhz=req.tolerance_mhz,
            cot_type=req.cot_type,
            priority=req.priority,
            enabled=req.enabled,
        )
        await hub.broadcast_dashboard_state()
        return {"entry": entry.model_dump(mode="json"), "alerts": hub.alerts.state_dict()}

    @application.delete("/api/v1/alerts/watchlist/{entry_id}")
    async def delete_watchlist_entry(entry_id: str) -> dict[str, Any]:
        if not hub.alerts.remove_watchlist(entry_id):
            raise HTTPException(status_code=404, detail="Watchlist entry not found")
        await hub.broadcast_dashboard_state()
        return hub.alerts.state_dict()

    @application.post("/api/v1/alerts/geofences")
    async def add_geofence_zone(req: GeofenceCreateRequest) -> dict[str, Any]:
        if len(req.polygon) < 3:
            raise HTTPException(status_code=400, detail="Geofence polygon requires at least 3 vertices")
        zone = hub.alerts.add_geofence(
            name=req.name,
            polygon=req.polygon,
            cot_type=req.cot_type,
            enabled=req.enabled,
        )
        await hub.broadcast_dashboard_state()
        return {"zone": zone.model_dump(mode="json"), "alerts": hub.alerts.state_dict()}

    @application.delete("/api/v1/alerts/geofences/{zone_id}")
    async def delete_geofence_zone(zone_id: str) -> dict[str, Any]:
        if not hub.alerts.remove_geofence(zone_id):
            raise HTTPException(status_code=404, detail="Geofence zone not found")
        await hub.broadcast_dashboard_state()
        return hub.alerts.state_dict()

    # --- Mission Recorder, Replay & KML/KMZ Export ---
    @application.get("/api/v1/missions")
    async def list_missions() -> dict[str, Any]:
        return hub.missions.status_dict()

    @application.post("/api/v1/missions/start")
    async def start_mission(req: Optional[MissionStartRequest] = None) -> dict[str, Any]:
        status = hub.missions.start_recording(name=req.name if req else None)
        hub.missions.record_frame(
            stations=list(hub.tracker.stations.values()),
            tracks=list(hub.tracker.tracks.values()),
            force=True,
        )
        await hub.broadcast_dashboard_state()
        return status

    @application.post("/api/v1/missions/stop")
    async def stop_mission() -> dict[str, Any]:
        summary = hub.missions.stop_recording()
        await hub.broadcast_dashboard_state()
        return {"saved": summary, "missions": hub.missions.status_dict()}

    @application.get("/api/v1/missions/{mission_id}")
    async def get_mission_data(mission_id: str) -> dict[str, Any]:
        mission = hub.missions.get_mission(mission_id)
        if mission is None:
            raise HTTPException(status_code=404, detail="Mission not found")
        return mission

    @application.delete("/api/v1/missions/{mission_id}")
    async def delete_mission(mission_id: str) -> dict[str, Any]:
        if not hub.missions.delete_mission(mission_id):
            raise HTTPException(status_code=404, detail="Mission not found")
        await hub.broadcast_dashboard_state()
        return hub.missions.status_dict()

    @application.get("/api/v1/missions/{mission_id}/export.kml")
    async def export_mission_kml(mission_id: str) -> Response:
        kml = hub.missions.export_mission_kml(mission_id)
        if kml is None:
            raise HTTPException(status_code=404, detail="Mission not found")
        return Response(
            content=kml,
            media_type="application/vnd.google-earth.kml+xml",
            headers={"Content-Disposition": f'attachment; filename="{mission_id}.kml"'},
        )

    @application.get("/api/v1/missions/{mission_id}/export.kmz")
    async def export_mission_kmz(mission_id: str) -> Response:
        kml = hub.missions.export_mission_kml(mission_id)
        if kml is None:
            raise HTTPException(status_code=404, detail="Mission not found")
        return Response(
            content=build_kmz_bytes(kml),
            media_type="application/vnd.google-earth.kmz",
            headers={"Content-Disposition": f'attachment; filename="{mission_id}.kmz"'},
        )

    @application.get("/api/v1/export.kml")
    async def export_live_kml() -> Response:
        kml = build_kml_document(
            name=f"KrakenDF Live ({hub.area.name})",
            stations=[s.model_dump(mode="json") for s in hub.tracker.stations.values()],
            tracks=[t.model_dump(mode="json") for t in hub.tracker.tracks.values()],
        )
        return Response(
            content=kml,
            media_type="application/vnd.google-earth.kml+xml",
            headers={"Content-Disposition": 'attachment; filename="kraken_df_live.kml"'},
        )

    @application.get("/api/v1/export.kmz")
    async def export_live_kmz() -> Response:
        kml = build_kml_document(
            name=f"KrakenDF Live ({hub.area.name})",
            stations=[s.model_dump(mode="json") for s in hub.tracker.stations.values()],
            tracks=[t.model_dump(mode="json") for t in hub.tracker.tracks.values()],
        )
        return Response(
            content=build_kmz_bytes(kml),
            media_type="application/vnd.google-earth.kmz",
            headers={"Content-Disposition": 'attachment; filename="kraken_df_live.kmz"'},
        )

    # --- Offline Map Tiles (MBTiles + Local Disk Cache + Tactical Grid Fallback) ---
    @application.get("/tiles/{z}/{x}/{y}.png")
    async def serve_map_tile(z: int, x: int, y: int) -> Response:
        data, ctype, src = await hub.tiles.get_tile(z, x, y)
        return Response(
            content=data,
            media_type=ctype,
            headers={"X-Tile-Source": src, "Cache-Control": "public, max-age=86400"},
        )

    @application.get("/api/v1/tiles/status")
    async def get_tiles_status() -> dict[str, Any]:
        return hub.tiles.status_dict()

    @application.post("/api/v1/tiles/mode")
    async def set_tiles_mode(allow_online_fetch: bool = Form(...)) -> dict[str, Any]:
        hub.tiles.allow_online_fetch = allow_online_fetch
        await hub.broadcast_dashboard_state()
        return hub.tiles.status_dict()

    @application.post("/api/v1/tiles/mbtiles")
    async def upload_mbtiles(file: UploadFile = File(...)) -> dict[str, Any]:
        out_dir = Path(hub.config.tile_cache_dir).parent / "maps"
        out_dir.mkdir(parents=True, exist_ok=True)
        fname = Path(file.filename or "offline.mbtiles").name
        if not fname.lower().endswith(".mbtiles"):
            fname += ".mbtiles"
        dest = out_dir / fname
        tmp_dest = out_dir / f".{fname}.upload.tmp"
        total_bytes = 0
        try:
            with tmp_dest.open("wb") as fh:
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    fh.write(chunk)
            if total_bytes == 0:
                tmp_dest.unlink(missing_ok=True)
                raise HTTPException(status_code=400, detail="Empty MBTiles file")
            tmp_dest.replace(dest)
            status = hub.tiles.load_mbtiles(dest)
        except HTTPException:
            raise
        except Exception as exc:
            tmp_dest.unlink(missing_ok=True)
            raise HTTPException(status_code=400, detail=f"Invalid MBTiles file: {exc}")
        await hub.broadcast_dashboard_state()
        return status

    # --- Pre-Field Site Deployment Planner ---
    @application.get("/api/v1/planner")
    async def get_planner_state(grid_size: int = 24) -> dict[str, Any]:
        return {
            "plan": hub.deployment_plan.model_dump(mode="json"),
            "analysis": analyze_deployment_plan(hub.deployment_plan, grid_size=grid_size),
        }

    @application.post("/api/v1/planner/analyze")
    async def analyze_planner(plan: DeploymentPlan, grid_size: int = 24) -> dict[str, Any]:
        hub.save_deployment_plan(plan)
        return {
            "plan": plan.model_dump(mode="json"),
            "analysis": analyze_deployment_plan(plan, grid_size=grid_size),
        }

    @application.post("/api/v1/planner/auto-triangle")
    async def auto_triangle_plan(req: Optional[PlannerAutoTriangleRequest] = None) -> dict[str, Any]:
        area_ref = hub.area
        if req and req.center_lat is not None and req.center_lon is not None:
            area_ref = hub.area.model_copy(
                update={"center_lat": req.center_lat, "center_lon": req.center_lon}
            )
        plan = build_default_triangle_plan(
            area=area_ref,
            freq_mhz=req.freq_mhz if req else hub.active_freq_mhz,
            baseline_km=req.baseline_km if req else None,
            antenna_height_m=req.antenna_height_m if req else 10.0,
        )
        # Preserve server_host / server_port / pi_username from existing plan
        plan.server_host = hub.deployment_plan.server_host
        plan.server_port = hub.deployment_plan.server_port
        plan.pi_username = hub.deployment_plan.pi_username
        hub.save_deployment_plan(plan)
        return {
            "plan": plan.model_dump(mode="json"),
            "analysis": analyze_deployment_plan(plan, grid_size=24),
        }

    @application.post("/api/v1/planner/probe")
    async def probe_planner_point(req: PlannerProbeRequest) -> dict[str, Any]:
        hub.deployment_plan.probe_lat = round(req.lat, 6)
        hub.deployment_plan.probe_lon = round(req.lon, 6)
        hub.save_deployment_plan(hub.deployment_plan)
        res = evaluate_point_geometry(
            stations=hub.deployment_plan.stations,
            target_lat=req.lat,
            target_lon=req.lon,
            freq_mhz=hub.deployment_plan.freq_mhz,
            tx_height_m=hub.deployment_plan.tx_height_m,
            tx_power_dbm=hub.deployment_plan.tx_power_dbm,
        )
        return {"probe": res}

    @application.get("/api/v1/planner/export.zip")
    async def export_planner_station_bundle() -> Response:
        zip_bytes = build_deployment_station_bundle_zip(hub.deployment_plan)
        return Response(
            content=zip_bytes,
            media_type="application/zip",
            headers={"Content-Disposition": 'attachment; filename="kraken_df_deployment_bundle.zip"'},
        )

    @application.get("/api/v1/planner/export.kmz")
    async def export_planner_kmz() -> Response:
        kmz_bytes = build_deployment_kmz(hub.deployment_plan)
        return Response(
            content=kmz_bytes,
            media_type="application/vnd.google-earth.kmz",
            headers={"Content-Disposition": 'attachment; filename="kraken_df_deployment_plan.kmz"'},
        )

    @application.post("/api/v1/planner/terrain-profile")
    async def get_planner_terrain_profile(req: PlannerTerrainProfileRequest) -> dict[str, Any]:
        plan = hub.deployment_plan
        tasks = [
            compute_station_terrain_profile(
                provider=hub.terrain,
                station_lat=st.lat,
                station_lon=st.lon,
                rx_height_m=st.antenna_height_m,
                target_lat=req.lat,
                target_lon=req.lon,
                tx_height_m=plan.tx_height_m,
                freq_mhz=plan.freq_mhz,
                tx_power_dbm=plan.tx_power_dbm,
                num_samples=req.num_samples,
            )
            for st in plan.stations
        ]
        raw_profiles = await asyncio.gather(*tasks) if tasks else []
        station_profiles = []
        for st, prof in zip(plan.stations, raw_profiles):
            station_profiles.append(
                {
                    "station_id": st.station_id,
                    "callsign": st.callsign,
                    "station_lat": st.lat,
                    "station_lon": st.lon,
                    "antenna_height_m": st.antenna_height_m,
                    **prof,
                }
            )
        return {
            "target_lat": round(req.lat, 6),
            "target_lon": round(req.lon, 6),
            "target_mgrs": wgs84_to_mgrs(req.lat, req.lon),
            "clear_count": sum(1 for s in station_profiles if s["los_status"] == "CLEAR"),
            "partial_count": sum(1 for s in station_profiles if s["los_status"] == "FRESNEL_PARTIAL"),
            "blocked_count": sum(1 for s in station_profiles if s["los_status"] == "BLOCKED"),
            "stations": station_profiles,
            "srtm_status": hub.terrain.status_dict(),
        }

    @application.get("/api/v1/planner/srtm/status")
    async def get_srtm_status() -> dict[str, Any]:
        return hub.terrain.status_dict()

    @application.post("/api/v1/planner/srtm")
    async def upload_srtm_file(file: UploadFile = File(...)) -> dict[str, Any]:
        fname = Path(file.filename or "tile.hgt").name
        suffix = ".zip" if fname.lower().endswith(".zip") else ".hgt"
        tmp_path: Optional[Path] = None
        total_bytes = 0
        try:
            with tempfile.NamedTemporaryFile(suffix=suffix, delete=False) as tf:
                tmp_path = Path(tf.name)
                while True:
                    chunk = await file.read(1024 * 1024)
                    if not chunk:
                        break
                    total_bytes += len(chunk)
                    tf.write(chunk)
            if total_bytes == 0:
                raise HTTPException(status_code=400, detail="Empty SRTM file")
            imported = hub.terrain.import_srtm_from_path(fname, tmp_path)
        except HTTPException:
            raise
        except Exception as exc:
            raise HTTPException(status_code=400, detail=str(exc))
        finally:
            if tmp_path is not None:
                try:
                    tmp_path.unlink(missing_ok=True)
                except OSError:
                    pass
        return {"imported": imported, "status": hub.terrain.status_dict()}

    # --- Station WebSocket (Edge Agents connect here) ---
    @application.websocket("/ws/station/{station_id}")
    async def ws_station(websocket: WebSocket, station_id: str) -> None:
        if not _is_token_valid(_extract_request_token(websocket.headers, websocket.query_params)):
            await websocket.close(code=4401)
            return
        await websocket.accept()
        hub.station_sockets[station_id] = websocket
        hub.tracker.set_station_ws_connected(station_id, True)
        try:
            while True:
                raw = await websocket.receive_text()
                msg = json.loads(raw)
                msg_type = msg.get("type")
                if msg_type == "hello":
                    lat_v = float(msg.get("lat", hub.area.center_lat))
                    lon_v = float(msg.get("lon", hub.area.center_lon))
                    st = StationStatus(
                        station_id=station_id,
                        callsign=msg.get("callsign", station_id.upper()),
                        mode=StationMode(msg.get("mode", "fixed")),
                        online=True,
                        lat=lat_v,
                        lon=lon_v,
                        mgrs=wgs84_to_mgrs(lat_v, lon_v),
                        alt_m=float(msg.get("alt_m", 0.0)),
                        heading_deg=float(msg.get("heading_deg", 0.0)),
                        cal_offset_deg=float(msg.get("cal_offset_deg", 0.0)),
                        freq_mhz=hub.active_freq_mhz,
                        ant_spacing_m=float(msg.get("ant_spacing_m", hub.active_ant_spacing_m)),
                        ws_connected=True,
                        gps_fix=bool(msg.get("gps_fix", False)),
                        time_source=str(msg.get("time_source", "UNKNOWN")),
                        cpu_temp_c=msg.get("cpu_temp_c"),
                        cpu_load_pct=msg.get("cpu_load_pct"),
                        mem_used_pct=msg.get("mem_used_pct"),
                        uptime_sec=msg.get("uptime_sec"),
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
                    st = hub.tracker.update_station_timesync(
                        station_id=station_id,
                        clock_offset_ms=float(msg.get("clock_offset_ms", 0.0)),
                        rtt_ms=float(msg["rtt_ms"]) if msg.get("rtt_ms") is not None else None,
                        time_source=msg.get("time_source"),
                        gps_fix=msg.get("gps_fix"),
                    )
                    if st is not None:
                        if msg.get("cpu_temp_c") is not None:
                            st.cpu_temp_c = float(msg["cpu_temp_c"])
                        if msg.get("cpu_load_pct") is not None:
                            st.cpu_load_pct = float(msg["cpu_load_pct"])
                        if msg.get("mem_used_pct") is not None:
                            st.mem_used_pct = float(msg["mem_used_pct"])
                        if msg.get("uptime_sec") is not None:
                            st.uptime_sec = float(msg["uptime_sec"])
                    await hub.broadcast_dashboard_state()
                elif msg_type == "bearing" and isinstance(msg.get("data"), dict):
                    report = BearingReport(**msg["data"])
                    await hub.handle_bearing(report)
                elif msg_type == "tune_ack":
                    logger.info("Station %s tune ack: %s", station_id, msg)
                elif msg_type == "calibrate_ack":
                    logger.info("Station %s calibrate ack: %s", station_id, msg)
        except WebSocketDisconnect:
            pass
        except Exception as exc:
            logger.warning("Station WS %s error: %s", station_id, exc)
        finally:
            if hub.station_sockets.get(station_id) is websocket:
                hub.station_sockets.pop(station_id, None)
                hub.tracker.set_station_ws_connected(station_id, False)
            await hub.broadcast_dashboard_state()

    # --- Dashboard WebSocket (Live tactical map feed) ---
    @application.websocket("/ws/dashboard")
    async def ws_dashboard(websocket: WebSocket) -> None:
        if not _is_token_valid(_extract_request_token(websocket.headers, websocket.query_params)):
            await websocket.close(code=4401)
            return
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
