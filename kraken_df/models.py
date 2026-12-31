"""Core data models for stations, DoA bearings, triangulated targets, commands, and ATAK config."""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum
from typing import Any, Optional

from pydantic import BaseModel, Field


def utc_now() -> datetime:
    return datetime.now(timezone.utc)


class StationMode(str, Enum):
    FIXED = "fixed"
    MOBILE = "mobile"


class BandType(str, Enum):
    VHF = "VHF"
    UHF = "UHF"
    CUSTOM = "CUSTOM"


class TrackState(str, Enum):
    TENTATIVE = "tentative"
    CONFIRMED = "confirmed"
    STALE = "stale"


class FrequencyProfile(BaseModel):
    """Frequency & UCA antenna spacing profile for VHF/UHF synchronized tuning."""

    name: str
    band: BandType = BandType.VHF
    freq_mhz: float = Field(..., gt=24.0, lt=1766.0)
    ant_spacing_m: float = Field(
        default=0.30,
        gt=0.02,
        lt=5.0,
        description="KrakenSDR UCA inter-element spacing in meters (typically 0.30-0.45 lambda)",
    )
    gain_db: float = Field(default=29.7, ge=0.0, le=49.6)
    squelch_db: float = Field(default=-40.0)
    vfo_bw_khz: float = Field(default=12.5, gt=1.0, le=2400.0)
    ant_arrangement: str = Field(default="UCA")


class StationConfig(BaseModel):
    station_id: str
    callsign: str
    mode: StationMode = StationMode.FIXED
    lat: float = Field(default=13.7563, ge=-90.0, le=90.0)
    lon: float = Field(default=100.5018, ge=-180.0, le=180.0)
    alt_m: float = 0.0
    heading_deg: float = Field(default=0.0, ge=0.0, lt=360.0)
    cal_offset_deg: float = Field(
        default=0.0,
        description="Fixed antenna-north calibration offset in degrees",
    )
    magnetic_declination_deg: float = 0.0


class TimeSyncQuality(str, Enum):
    LOCKED = "locked"      # |offset| < warn_ms (e.g. < 250 ms)
    DEGRADED = "degraded"  # warn_ms <= |offset| < compensate_ms
    DRIFTED = "drifted"    # |offset| >= compensate_ms (auto-compensated if enabled)
    UNKNOWN = "unknown"


class BearingReport(BaseModel):
    """Single DoA measurement reported by a KrakenSDR station."""

    station_id: str
    callsign: Optional[str] = None
    timestamp: datetime = Field(default_factory=utc_now)
    mode: StationMode = StationMode.FIXED

    # Station pose at time of measurement
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    alt_m: float = 0.0
    heading_deg: float = Field(default=0.0, ge=0.0, lt=360.0)
    speed_mps: float = 0.0

    # RF & DoA measurement
    freq_mhz: float = Field(..., gt=24.0, lt=1766.0)
    doa_relative_deg: float = Field(
        ...,
        description="DoA clockwise from antenna reference (0-360 deg)",
    )
    true_bearing_deg: float = Field(
        ...,
        description="True North azimuth bearing from station toward emitter (0-360 deg)",
    )
    confidence: float = Field(
        default=5.0,
        ge=0.0,
        description="KrakenSDR DoA confidence metric (higher is sharper MUSIC peak)",
    )
    power_db: float = Field(default=-50.0, description="Max channel power / RSSI in dB")
    snr_db: Optional[float] = None
    ant_spacing_m: Optional[float] = None

    # Optional GPS & Time-Sync health telemetry
    gps_fix: Optional[bool] = None
    time_source: Optional[str] = None  # "GPS+PPS", "GPS", "NTP", "LOCAL", "SIM"
    chrony_offset_ms: Optional[float] = None

    # Optional Raspberry Pi / Edge Node system health & calibration telemetry
    cal_offset_deg: Optional[float] = None
    cpu_temp_c: Optional[float] = None
    cpu_load_pct: Optional[float] = None
    mem_used_pct: Optional[float] = None
    uptime_sec: Optional[float] = None


class StationStatus(BaseModel):
    """Live state of a registered KrakenSDR station on the central server."""

    station_id: str
    callsign: str
    mode: StationMode = StationMode.FIXED
    online: bool = True
    lat: float
    lon: float
    mgrs: str = ""
    alt_m: float = 0.0
    heading_deg: float = 0.0
    cal_offset_deg: float = 0.0
    speed_mps: float = 0.0
    freq_mhz: float = 145.0
    ant_spacing_m: float = 0.30
    last_bearing_deg: Optional[float] = None
    last_confidence: Optional[float] = None
    last_power_db: Optional[float] = None
    last_seen: datetime = Field(default_factory=utc_now)
    reports_count: int = 0
    ws_connected: bool = False

    # Time synchronization & GPS health
    gps_fix: bool = False
    time_source: str = "UNKNOWN"
    clock_offset_ms: Optional[float] = None  # station_clock - server_clock (ms)
    rtt_ms: Optional[float] = None
    time_sync_quality: TimeSyncQuality = TimeSyncQuality.UNKNOWN
    clock_compensated: bool = False

    # Raspberry Pi / Edge Node hardware health
    cpu_temp_c: Optional[float] = None
    cpu_load_pct: Optional[float] = None
    mem_used_pct: Optional[float] = None
    uptime_sec: Optional[float] = None


class ErrorEllipse(BaseModel):
    """95% horizontal uncertainty ellipse in meters."""

    semi_major_m: float = Field(..., ge=0.0)
    semi_minor_m: float = Field(..., ge=0.0)
    angle_deg: float = Field(
        default=0.0,
        description="Orientation of semi-major axis clockwise from True North (deg)",
    )
    cep_m: float = Field(..., ge=0.0, description="Circular Error (50% or 95% radius for CoT ce)")


class StationBearingUsed(BaseModel):
    station_id: str
    callsign: str
    lat: float
    lon: float
    true_bearing_deg: float
    confidence: float
    power_db: float
    residual_deg: float
    weight: float
    rejected: bool = False


class TargetFix(BaseModel):
    """Single triangulated geolocation estimate from 2 or more stations."""

    timestamp: datetime = Field(default_factory=utc_now)
    freq_mhz: float
    band: BandType = BandType.VHF
    lat: float
    lon: float
    alt_m: float = 0.0
    ellipse: ErrorEllipse
    gdop: float = Field(default=1.0, ge=0.0)
    rms_residual_deg: float = Field(default=0.0, ge=0.0)
    avg_confidence: float = Field(default=0.0, ge=0.0)
    max_power_db: float = -100.0
    num_stations: int = 0
    bearings: list[StationBearingUsed] = Field(default_factory=list)


class TargetTrack(BaseModel):
    """Smoothed, persistent emitter track published to ATAK and Web Dashboard."""

    track_id: str
    callsign: str
    freq_mhz: float
    band: BandType = BandType.VHF
    state: TrackState = TrackState.TENTATIVE
    lat: float
    lon: float
    mgrs: str = ""
    alt_m: float = 0.0
    speed_mps: float = 0.0
    course_deg: float = 0.0
    ellipse: ErrorEllipse
    gdop: float = 1.0
    rms_residual_deg: float = 0.0
    avg_confidence: float = 0.0
    max_power_db: float = -100.0
    num_stations: int = 0
    hit_count: int = 1
    first_seen: datetime = Field(default_factory=utc_now)
    last_seen: datetime = Field(default_factory=utc_now)
    bearings: list[StationBearingUsed] = Field(default_factory=list)
    history: list[tuple[float, float]] = Field(default_factory=list)
    cot_type_override: Optional[str] = None
    alert_tags: list[str] = Field(default_factory=list)


class StationTuneCommand(BaseModel):
    """Command pushed from Central Server to all Edge Agents to tune in sync."""

    command: str = "tune"
    freq_mhz: float = Field(..., gt=24.0, lt=1766.0)
    ant_spacing_m: Optional[float] = Field(default=None, gt=0.02, lt=5.0)
    gain_db: Optional[float] = Field(default=None, ge=0.0, le=49.6)
    squelch_db: Optional[float] = None
    vfo_bw_khz: Optional[float] = Field(default=None, gt=1.0, le=2400.0)
    target_stations: Optional[list[str]] = None  # None means broadcast to all stations


class StationCalibrateCommand(BaseModel):
    """Command pushed from Central Server to update & persist antenna cal_offset_deg on an Edge Agent."""

    command: str = "calibrate"
    cal_offset_deg: float = Field(..., ge=-180.0, le=180.0)
    persist: bool = True


class AtakTransportConfig(BaseModel):
    """Configuration for ATAK CoT outputs (UDP Multicast, UDP Unicast, TAK Server TCP/TLS)."""

    enabled: bool = True

    # 1. UDP Multicast (standard ATAK local mesh)
    udp_multicast_enabled: bool = True
    udp_multicast_group: str = "239.2.3.1"
    udp_multicast_port: int = 6969
    udp_multicast_ttl: int = 2
    udp_multicast_iface: Optional[str] = None

    # 2. UDP Unicast (direct to one or more ATAK EUD IPs, e.g. ["192.168.1.50:4242"])
    udp_unicast_enabled: bool = False
    udp_unicast_targets: list[str] = Field(default_factory=list)

    # 3. TAK Server TCP or TLS (OpenTAKServer / FreeTAKServer / Official TAK Server)
    tak_server_enabled: bool = False
    tak_server_host: str = "127.0.0.1"
    tak_server_port: int = 8089
    tak_server_use_tls: bool = True
    tak_server_ca_cert: Optional[str] = None
    tak_server_client_cert: Optional[str] = None
    tak_server_client_key: Optional[str] = None
    tak_server_verify_hostname: bool = False
    tak_server_data_package: Optional[str] = Field(
        default=None,
        description="Optional path to ATAK Data Package (.zip) or client .p12 to auto-extract on startup",
    )
    tak_server_p12_password: Optional[str] = None
    tak_certs_dir: str = "certs/tak"

    # CoT display options
    publish_stations: bool = True
    publish_lobs: bool = True
    publish_error_ellipse: bool = True
    lob_length_km: float = Field(default=25.0, gt=0.5, le=200.0)
    target_cot_type: str = Field(
        default="a-u-G-E-S",
        description="CoT type for detected RF emitter (a-u-G-E-S = Unknown Ground Sensor/Emitter, a-h-G = Hostile Ground)",
    )
    station_cot_type: str = Field(
        default="a-f-G-E-S",
        description="CoT type for KrakenSDR DF station (Friendly Ground Equipment Sensor)",
    )
    target_stale_sec: int = Field(default=45, ge=5, le=3600)
    station_stale_sec: int = Field(default=60, ge=5, le=3600)
    min_publish_interval_sec: float = Field(default=1.0, ge=0.2, le=60.0)


class FusionConfig(BaseModel):
    """Tuning parameters for the 3-station triangulation & track manager."""

    window_sec: float = Field(
        default=3.0,
        ge=0.5,
        le=30.0,
        description="Max age of station bearings to fuse together",
    )
    freq_tolerance_mhz: float = Field(
        default=0.05,
        ge=0.001,
        le=5.0,
        description="Max frequency delta between stations to treat as same emitter",
    )
    min_stations: int = Field(default=2, ge=2, le=10)
    min_confidence: float = Field(default=1.5, ge=0.0)
    min_power_db: float = Field(default=-95.0)
    max_residual_deg: float = Field(
        default=18.0,
        ge=2.0,
        le=60.0,
        description="Outlier rejection threshold when 3+ stations report",
    )
    max_range_km: float = Field(
        default=100.0,
        ge=1.0,
        le=500.0,
        description="Discard intersections unrealistically far from station centroid",
    )
    smoothing_alpha: float = Field(
        default=0.35,
        gt=0.0,
        le=1.0,
        description="Exponential smoothing factor for track positions (lower = smoother)",
    )
    confirm_hits: int = Field(default=2, ge=1, le=20)
    track_stale_sec: float = Field(default=20.0, ge=3.0, le=300.0)
    track_drop_sec: float = Field(default=90.0, ge=10.0, le=3600.0)
    cluster_radius_km: float = Field(default=5.0, ge=0.1, le=100.0)
    auto_compensate_clock_drift: bool = Field(
        default=True,
        description="Automatically compensate bearing timestamps when a station clock drifts > threshold",
    )
    clock_drift_warn_ms: float = Field(default=250.0, ge=10.0, le=10000.0)
    clock_drift_compensate_ms: float = Field(default=1000.0, ge=50.0, le=60000.0)
    use_kalman_filter: bool = Field(
        default=True,
        description="Use 2D Constant-Velocity Kalman Filter for moving target tracking & velocity",
    )
    kalman_process_accel: float = Field(default=1.8, ge=0.1, le=25.0)

    # 1-Kraken Mobile / Multi-Point Synthetic Baseline Mode
    single_station_mode: bool = Field(
        default=False,
        description="Enable triangulation from 1 mobile/relocated KrakenSDR using spatially separated bearing snapshots",
    )
    single_station_min_spacing_m: float = Field(
        default=80.0,
        ge=20.0,
        le=5000.0,
        description="Minimum ground distance (m) between captured vantage points",
    )
    single_station_window_sec: float = Field(
        default=180.0,
        ge=15.0,
        le=1800.0,
        description="Maximum age (s) of captured vantage points in 1-Kraken mode",
    )
    single_station_max_points: int = Field(
        default=10,
        ge=2,
        le=30,
        description="Maximum spatial vantage snapshots retained per station/frequency",
    )


class VantageSnapshot(BaseModel):
    """Spatially separated bearing snapshot captured in 1-Kraken Mobile / Multi-Point mode."""

    snapshot_id: str
    station_id: str
    callsign: str
    timestamp: datetime
    lat: float
    lon: float
    freq_mhz: float
    true_bearing_deg: float
    confidence: float
    power_db: float
    manual_pin: bool = False


class ScannerState(str, Enum):
    STOPPED = "stopped"
    SETTLING = "settling"
    SCANNING = "scanning"
    HOLDING = "holding"


class ScanChannel(BaseModel):
    """Single VHF/UHF channel entry in the synchronized 3-station hopping list."""

    channel_id: str
    label: str
    freq_mhz: float = Field(..., gt=24.0, lt=1766.0)
    band: Optional[BandType] = None
    ant_spacing_m: Optional[float] = Field(default=None, gt=0.02, lt=5.0)
    gain_db: Optional[float] = Field(default=None, ge=0.0, le=49.6)
    squelch_db: Optional[float] = None
    vfo_bw_khz: Optional[float] = Field(default=None, gt=1.0, le=2400.0)
    dwell_sec: Optional[float] = Field(default=None, ge=0.2, le=120.0)
    enabled: bool = True
    hit_count: int = 0
    last_hit: Optional[datetime] = None


class ScannerConfig(BaseModel):
    """Configuration for synchronized 3-station Auto Frequency Scanner / Hopping List."""

    dwell_sec: float = Field(
        default=4.0,
        ge=0.2,
        le=120.0,
        description="Default dwell time per channel in seconds",
    )
    settle_sec: float = Field(
        default=1.0,
        ge=0.0,
        le=15.0,
        description="Grace time after tuning for KrakenSDR hardware settle / phase re-cal",
    )
    hold_on_signal: bool = Field(
        default=True,
        description="Hold on current channel when a valid emitter signal is detected",
    )
    hold_sec: float = Field(
        default=6.0,
        ge=0.5,
        le=120.0,
        description="Additional dwell hold after last detected hit on the active channel",
    )
    max_hold_sec: float = Field(
        default=25.0,
        ge=1.0,
        le=300.0,
        description="Maximum total hold duration before advancing to next channel",
    )
    min_hold_confidence: float = Field(default=2.0, ge=0.0)
    min_hold_power_db: float = Field(default=-82.0)
    lock_ant_spacing_m: Optional[float] = Field(
        default=None,
        gt=0.02,
        lt=5.0,
        description="Optional fixed UCA spacing override when scanning VHF+UHF on one physical array",
    )
    channels: list[ScanChannel] = Field(default_factory=list)


class AreaConfig(BaseModel):
    """Default map center and operating area configuration (editable & persisted)."""

    name: str = "Bangkok / Metro"
    center_lat: float = Field(default=13.7563, ge=-90.0, le=90.0)
    center_lon: float = Field(default=100.5018, ge=-180.0, le=180.0)
    zoom: int = Field(default=12, ge=4, le=18)
    baseline_km: float = Field(
        default=10.0,
        ge=0.5,
        le=150.0,
        description="Nominal inter-station baseline distance in km (used for simulator / planning)",
    )


class WatchlistEntry(BaseModel):
    """Monitored frequency rule triggering alerts and ATAK CoT type escalation."""

    entry_id: str
    label: str
    freq_mhz: float = Field(..., gt=24.0, lt=1766.0)
    tolerance_mhz: float = Field(default=0.05, ge=0.001, le=2.0)
    cot_type: str = Field(default="a-h-G-E-S", description="CoT type override (e.g. a-h-G-E-S Hostile)")
    priority: str = Field(default="high")
    enabled: bool = True


class GeofenceZone(BaseModel):
    """Geographic polygon zone triggering alerts when an emitter is detected inside."""

    zone_id: str
    name: str
    polygon: list[tuple[float, float]] = Field(
        ...,
        min_length=3,
        description="Ordered [(lat, lon), ...] vertices of the geofence polygon",
    )
    cot_type: str = Field(default="a-h-G-E-S")
    enabled: bool = True


class AlertChannelConfig(BaseModel):
    """Notification channel settings (Telegram Bot, Webhook, Dashboard Audio)."""

    enabled: bool = True
    telegram_enabled: bool = False
    telegram_bot_token: Optional[str] = None
    telegram_chat_id: Optional[str] = None
    webhook_enabled: bool = False
    webhook_url: Optional[str] = None
    cooldown_sec: float = Field(default=30.0, ge=1.0, le=3600.0)
    sound_alert: bool = True


class AlertEvent(BaseModel):
    """Triggered Watchlist or Geofence alert record."""

    alert_id: str
    timestamp: datetime = Field(default_factory=utc_now)
    rule_type: str  # "watchlist" or "geofence"
    rule_id: str
    rule_name: str
    track_id: str
    callsign: str
    freq_mhz: float
    lat: float
    lon: float
    mgrs: str = ""
    cep_m: float = 0.0
    cot_type_override: str = "a-h-G-E-S"
    message: str


class PlannedStation(BaseModel):
    """Candidate DF station site in the Pre-Deployment Site Planner."""

    station_id: str
    callsign: str
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    antenna_height_m: float = Field(default=10.0, ge=0.5, le=500.0)
    mode: StationMode = StationMode.FIXED
    bearing_sigma_deg: float = Field(default=3.0, ge=0.5, le=20.0)
    notes: str = ""


class DeploymentPlan(BaseModel):
    """Complete pre-field RF DF deployment plan (sites, target band, antenna heights, probe point)."""

    plan_name: str = "Field Deployment Plan"
    freq_mhz: float = Field(default=145.000, gt=24.0, lt=1766.0)
    tx_height_m: float = Field(default=1.5, ge=0.5, le=500.0)
    tx_power_dbm: float = Field(default=37.0, ge=0.0, le=60.0)
    server_host: str = "100.64.0.10"
    server_port: int = 8080
    pi_username: str = "krakenrf"
    stations: list[PlannedStation] = Field(default_factory=list)
    probe_lat: Optional[float] = None
    probe_lon: Optional[float] = None


class ServerAppConfig(BaseModel):
    host: str = "0.0.0.0"
    port: int = 8080
    api_token: Optional[str] = Field(
        default=None,
        description="Optional Bearer / X-API-Key token protecting /api/v1/* and /ws/* endpoints (or KRAKEN_DF_API_TOKEN env var)",
    )
    db_path: str = "data/kraken_df.db"
    area_state_path: str = "data/area_config.json"
    plan_state_path: str = "data/deployment_plan.json"
    missions_dir: str = "data/missions"
    offline_mbtiles_path: Optional[str] = None
    tile_cache_dir: str = "data/tiles"
    srtm_dir: str = "data/srtm"
    elevation_cache_path: str = "data/elevation_cache.json"
    area: AreaConfig = Field(default_factory=AreaConfig)
    fusion: FusionConfig = Field(default_factory=FusionConfig)
    atak: AtakTransportConfig = Field(default_factory=AtakTransportConfig)
    scanner: ScannerConfig = Field(default_factory=ScannerConfig)
    alerts: AlertChannelConfig = Field(default_factory=AlertChannelConfig)
    watchlist: list[WatchlistEntry] = Field(default_factory=list)
    geofences: list[GeofenceZone] = Field(default_factory=list)
    presets: list[FrequencyProfile] = Field(default_factory=list)
    extra: dict[str, Any] = Field(default_factory=dict)


def classify_band(freq_mhz: float) -> BandType:
    if 30.0 <= freq_mhz < 300.0:
        return BandType.VHF
    if 300.0 <= freq_mhz <= 3000.0:
        return BandType.UHF
    return BandType.CUSTOM


def recommended_uca_spacing_m(freq_mhz: float, fraction_lambda: float = 0.38) -> float:
    """Calculate recommended UCA inter-element spacing in meters (< 0.5 lambda to avoid aliasing)."""
    c = 299.792458  # speed of light in MHz * m
    wavelength_m = c / freq_mhz
    return round(wavelength_m * fraction_lambda, 3)
