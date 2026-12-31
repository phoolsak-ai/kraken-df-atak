#!/usr/bin/env python3
"""Pre-Flight Field Readiness Check for KrakenSDR 3-Station DF & ATAK System.

Verifies dependencies, disk space, Pi CPU temp/RAM, GPS/Chrony time sync,
Central Server HTTP health, TAK Server mTLS certificate validity, offline
MBTiles map availability, and local krakensdr_doa connectivity before deployment.

Examples:
  python tools/preflight_check.py --mode server --server-url http://127.0.0.1:8080
  python tools/preflight_check.py --mode edge --config /etc/kraken-df/station.yaml
  python tools/preflight_check.py --mode all --json
"""

from __future__ import annotations

import argparse
import asyncio
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
import importlib
import json
from pathlib import Path
import shutil
import sys
from typing import Any, Iterable, Optional

import httpx
import yaml

# Ensure repo root is importable when invoked as `python tools/preflight_check.py`
REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from kraken_df.edge.syshealth import probe_system_health  # noqa: E402
from kraken_df.edge.timesync import probe_local_timesync  # noqa: E402


@dataclass
class CheckResult:
    name: str
    status: str  # PASS | WARN | FAIL | SKIP
    detail: str


def check_python_packages(mode: str) -> CheckResult:
    required = ["httpx", "websockets", "yaml", "pydantic"]
    if mode in {"server", "all"}:
        required += ["fastapi", "uvicorn", "numpy", "scipy", "cryptography"]
    missing = []
    for mod in required:
        try:
            importlib.import_module(mod)
        except ImportError:
            missing.append(mod)
    if missing:
        return CheckResult(
            "Python Dependencies",
            "FAIL",
            f"Missing modules: {', '.join(missing)} (run pip install -r requirements.txt)",
        )
    return CheckResult(
        "Python Dependencies",
        "PASS",
        f"Python {sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro} + {len(required)} core packages OK",
    )


def check_disk_and_hardware(path: Path = REPO_ROOT) -> list[CheckResult]:
    results: list[CheckResult] = []
    try:
        usage = shutil.disk_usage(str(path))
        free_gb = usage.free / (1024**3)
        if free_gb < 0.5:
            results.append(CheckResult("Disk Space", "FAIL", f"Critically low free space: {free_gb:.2f} GB"))
        elif free_gb < 2.0:
            results.append(CheckResult("Disk Space", "WARN", f"Low free space: {free_gb:.2f} GB (missions/tiles need room)"))
        else:
            results.append(CheckResult("Disk Space", "PASS", f"{free_gb:.1f} GB available"))
    except Exception as exc:
        results.append(CheckResult("Disk Space", "WARN", f"Unable to inspect disk: {exc}"))

    health = probe_system_health()
    parts: list[str] = []
    status = "PASS"
    if health.cpu_temp_c is not None:
        parts.append(f"CPU {health.cpu_temp_c:.1f}°C")
        if health.cpu_temp_c >= 82.0:
            status = "FAIL"
        elif health.cpu_temp_c >= 70.0:
            status = "WARN"
    if health.cpu_load_pct is not None:
        parts.append(f"Load {health.cpu_load_pct:.0f}%")
    if health.mem_used_pct is not None:
        parts.append(f"RAM {health.mem_used_pct:.0f}%")
        if health.mem_used_pct >= 92.0 and status == "PASS":
            status = "WARN"
    if not parts:
        results.append(CheckResult("System Health", "SKIP", "Hardware thermal/load metrics unavailable"))
    else:
        results.append(CheckResult("System Health", status, " | ".join(parts)))
    return results


async def check_time_sync() -> CheckResult:
    ts = await probe_local_timesync()
    src = ts.time_source or "LOCAL"
    off = ts.chrony_offset_ms
    if src in {"GPS+PPS", "GPS", "NTP"}:
        off_str = f"{off:+.1f} ms" if off is not None else "locked"
        if off is not None and abs(off) > 250.0:
            return CheckResult("Time Sync (GPS/Chrony)", "WARN", f"Source={src}, offset={off_str} (>250ms)")
        return CheckResult("Time Sync (GPS/Chrony)", "PASS", f"Source={src}, offset={off_str}")
    return CheckResult(
        "Time Sync (GPS/Chrony)",
        "WARN",
        f"Source={src} (Chrony/GPS not active; run deploy/setup_gps_timesync.sh on field Pi)",
    )


def check_tak_certs(server_cfg: dict[str, Any], base_dir: Path = REPO_ROOT) -> CheckResult:
    atak_cfg = server_cfg.get("atak", {}) if isinstance(server_cfg, dict) else {}
    tak_enabled = bool(atak_cfg.get("tak_server_enabled", False))
    cert_path_raw = atak_cfg.get("tak_server_client_cert")
    if not cert_path_raw:
        default_cert = base_dir / "certs" / "tak" / "client.pem"
        if default_cert.exists():
            cert_path_raw = str(default_cert)
    if not cert_path_raw:
        if tak_enabled:
            return CheckResult("TAK mTLS Certificates", "FAIL", "tak_server_enabled=true but no client cert found")
        return CheckResult("TAK mTLS Certificates", "SKIP", "TAK Server mTLS disabled (UDP Multicast/Unicast mode)")

    cert_path = Path(cert_path_raw)
    if not cert_path.is_absolute():
        cert_path = base_dir / cert_path
    if not cert_path.exists():
        return CheckResult(
            "TAK mTLS Certificates",
            "FAIL" if tak_enabled else "WARN",
            f"Client cert not found: {cert_path}",
        )
    try:
        from cryptography import x509

        cert = x509.load_pem_x509_certificate(cert_path.read_bytes())
        not_after = getattr(cert, "not_valid_after_utc", None)
        if not_after is None:
            not_after = cert.not_valid_after.replace(tzinfo=timezone.utc)
        days_left = (not_after - datetime.now(timezone.utc)).days
        cn_attrs = cert.subject.get_attributes_for_oid(x509.oid.NameOID.COMMON_NAME)
        cn = cn_attrs[0].value if cn_attrs else "unknown"
        if days_left < 0:
            return CheckResult("TAK mTLS Certificates", "FAIL", f"EXPIRED {-days_left} days ago (CN={cn})")
        if days_left <= 14:
            return CheckResult("TAK mTLS Certificates", "WARN", f"Expires in {days_left} days (CN={cn})")
        return CheckResult("TAK mTLS Certificates", "PASS", f"Valid ({days_left} days left, CN={cn})")
    except Exception as exc:
        return CheckResult("TAK mTLS Certificates", "FAIL", f"Could not parse cert {cert_path}: {exc}")


def check_offline_maps(server_cfg: dict[str, Any], base_dir: Path = REPO_ROOT) -> CheckResult:
    mb_raw = server_cfg.get("offline_mbtiles_path") if isinstance(server_cfg, dict) else None
    if mb_raw:
        p = Path(mb_raw)
        if not p.is_absolute():
            p = base_dir / p
        if p.exists():
            mb_size = p.stat().st_size / (1024 * 1024)
            return CheckResult("Offline Map Tiles", "PASS", f"Configured MBTiles ready: {p.name} ({mb_size:.1f} MB)")
        return CheckResult("Offline Map Tiles", "WARN", f"Configured MBTiles missing: {p}")

    maps_dir = base_dir / "data" / "maps"
    mbtiles_files = sorted(maps_dir.glob("*.mbtiles")) if maps_dir.exists() else []
    if mbtiles_files:
        f = mbtiles_files[0]
        return CheckResult(
            "Offline Map Tiles",
            "PASS",
            f"Found {len(mbtiles_files)} MBTiles in data/maps/ ({f.name}, {f.stat().st_size / (1024**2):.1f} MB)",
        )

    cache_dir = base_dir / (server_cfg.get("tile_cache_dir", "data/tiles") if isinstance(server_cfg, dict) else "data/tiles")
    cached = sum(1 for _ in cache_dir.rglob("*.png")) if cache_dir.exists() else 0
    if cached > 0:
        return CheckResult("Offline Map Tiles", "PASS", f"{cached} cached PNG tiles on disk (no .mbtiles loaded)")
    return CheckResult(
        "Offline Map Tiles",
        "WARN",
        "No .mbtiles or cached tiles yet (run tools/download_mbtiles.py before offline mission)",
    )


async def check_server_http(server_url: str) -> CheckResult:
    url = server_url.rstrip("/") + "/api/v1/health"
    try:
        async with httpx.AsyncClient(timeout=4.0) as client:
            r = await client.get(url)
            if r.status_code == 200:
                d = r.json()
                return CheckResult(
                    "Central Server Health",
                    "PASS",
                    f"{server_url} OK | stations={d.get('stations', 0)} tracks={d.get('tracks', 0)} CoT_tx={d.get('atak_packets_sent', 0)}",
                )
            return CheckResult("Central Server Health", "FAIL", f"HTTP {r.status_code} from {url}")
    except Exception as exc:
        return CheckResult("Central Server Health", "WARN", f"Not reachable at {url} ({exc.__class__.__name__})")


async def check_edge_node(edge_cfg: dict[str, Any]) -> list[CheckResult]:
    results: list[CheckResult] = []
    if not edge_cfg:
        results.append(CheckResult("Station Config", "WARN", "No station.yaml provided/found"))
        return results

    st_id = edge_cfg.get("station_id", "unknown")
    mode = edge_cfg.get("mode", "fixed")
    cal = edge_cfg.get("cal_offset_deg", 0.0)
    results.append(CheckResult("Station Config", "PASS", f"id={st_id} mode={mode} cal_offset={cal}°"))

    doa_url = edge_cfg.get("kraken_doa_url", "http://127.0.0.1:8081/DOA_value.html")
    try:
        async with httpx.AsyncClient(timeout=3.0) as client:
            r = await client.get(doa_url)
            if r.status_code == 200 and r.text.strip():
                preview = r.text.strip().splitlines()[0][:60]
                results.append(CheckResult("KrakenSDR DoA Stream", "PASS", f"{doa_url} OK ({preview})"))
            else:
                results.append(CheckResult("KrakenSDR DoA Stream", "WARN", f"HTTP {r.status_code} at {doa_url}"))
    except Exception:
        results.append(
            CheckResult("KrakenSDR DoA Stream", "WARN", f"krakensdr_doa not running at {doa_url} (connect KrakenSDR)")
        )
    return results


async def check_telegram_bot(server_cfg: dict[str, Any]) -> CheckResult:
    alerts = server_cfg.get("alerts", {}) if isinstance(server_cfg, dict) else {}
    token = alerts.get("telegram_bot_token")
    if not alerts.get("telegram_enabled") or not token:
        return CheckResult("Telegram Bot Alert", "SKIP", "Telegram alerts not enabled in config")
    try:
        async with httpx.AsyncClient(timeout=5.0) as client:
            r = await client.get(f"https://api.telegram.org/bot{token}/getMe")
            if r.status_code == 200 and r.json().get("ok"):
                uname = r.json().get("result", {}).get("username", "bot")
                return CheckResult("Telegram Bot Alert", "PASS", f"Connected as @{uname}")
            return CheckResult("Telegram Bot Alert", "FAIL", f"Telegram API HTTP {r.status_code}")
    except Exception as exc:
        return CheckResult("Telegram Bot Alert", "WARN", f"Telegram unreachable ({exc.__class__.__name__})")


def _load_yaml_optional(path: Optional[str]) -> dict[str, Any]:
    if not path:
        return {}
    p = Path(path)
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


async def run_preflight(
    mode: str = "all",
    server_url: str = "http://127.0.0.1:8080",
    config_path: Optional[str] = None,
    check_telegram: bool = False,
    base_dir: Path = REPO_ROOT,
) -> list[CheckResult]:
    results: list[CheckResult] = []
    results.append(check_python_packages(mode))
    results.extend(check_disk_and_hardware(base_dir))
    results.append(await check_time_sync())

    cfg_data = _load_yaml_optional(config_path)

    if mode in {"server", "all"}:
        srv_cfg = cfg_data
        if not srv_cfg:
            for candidate in (Path("/etc/kraken-df/server.yaml"), base_dir / "server.yaml", base_dir / "config/server.yaml"):
                if candidate.exists():
                    srv_cfg = _load_yaml_optional(str(candidate))
                    break
        results.append(await check_server_http(server_url))
        results.append(check_tak_certs(srv_cfg, base_dir=base_dir))
        results.append(check_offline_maps(srv_cfg, base_dir=base_dir))
        if check_telegram:
            results.append(await check_telegram_bot(srv_cfg))

    if mode in {"edge", "all"}:
        edge_cfg = cfg_data if mode == "edge" else {}
        if not edge_cfg:
            for candidate in (Path("/etc/kraken-df/station.yaml"), base_dir / "station.yaml"):
                if candidate.exists():
                    edge_cfg = _load_yaml_optional(str(candidate))
                    break
        results.extend(await check_edge_node(edge_cfg))

    return results


def _print_table(results: list[CheckResult]) -> None:
    colors = {"PASS": "\033[92m", "WARN": "\033[93m", "FAIL": "\033[91m", "SKIP": "\033[90m"}
    reset = "\033[0m"
    print("=" * 78)
    print("  KrakenSDR 3-Station DF & ATAK — Pre-Flight Field Readiness Check")
    print("=" * 78)
    for r in results:
        c = colors.get(r.status, "")
        print(f"  {c}[{r.status:4s}]{reset} {r.name:<24s} : {r.detail}")
    print("-" * 78)
    counts = {k: sum(1 for r in results if r.status == k) for k in ("PASS", "WARN", "FAIL", "SKIP")}
    print(f"  Summary: PASS={counts['PASS']}  WARN={counts['WARN']}  FAIL={counts['FAIL']}  SKIP={counts['SKIP']}")
    print("=" * 78)


def main(argv: Optional[Iterable[str]] = None) -> int:
    p = argparse.ArgumentParser(description="Pre-flight field readiness check for KrakenSDR DF & ATAK.")
    p.add_argument("--mode", choices=["server", "edge", "all"], default="all")
    p.add_argument("--server-url", default="http://127.0.0.1:8080")
    p.add_argument("--config", default=None, help="Path to server.yaml or station.yaml")
    p.add_argument("--check-telegram", action="store_true", help="Test live Telegram Bot token via getMe")
    p.add_argument("--json", action="store_true", dest="as_json", help="Print JSON output")
    args = p.parse_args(list(argv) if argv is not None else None)

    results = asyncio.run(
        run_preflight(
            mode=args.mode,
            server_url=args.server_url,
            config_path=args.config,
            check_telegram=args.check_telegram,
        )
    )
    if args.as_json:
        print(json.dumps({"results": [asdict(r) for r in results]}, indent=2, ensure_ascii=False))
    else:
        _print_table(results)

    return 1 if any(r.status == "FAIL" for r in results) else 0


if __name__ == "__main__":
    raise SystemExit(main())
