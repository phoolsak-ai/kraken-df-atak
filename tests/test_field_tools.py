"""Unit and integration tests for field deployment tools (MBTiles downloader & Pre-Flight checker)."""

from __future__ import annotations

import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import subprocess

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from cryptography.x509.oid import NameOID
import pytest

from kraken_df.server.tiles import OfflineTileServer
from tools.download_mbtiles import (
    compute_bbox,
    create_mbtiles_db,
    enumerate_tiles,
    get_existing_xyz_tiles,
    insert_tile_xyz,
    latlon_to_tile_xy,
    main as mbtiles_main,
)
from tools.preflight_check import (
    check_offline_maps,
    check_python_packages,
    check_tak_certs,
    main as preflight_main,
    run_preflight,
)

TINY_PNG = (
    b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDR\x00\x00\x00\x01\x00\x00\x00\x01"
    b"\x08\x06\x00\x00\x00\x1f\x15\xc4\x89\x00\x00\x00\nIDATx\x9cc\x00\x01"
    b"\x00\x00\x05\x00\x01\r\n-\xb4\x00\x00\x00\x00IEND\xaeB`\x82"
)


@pytest.mark.asyncio
async def test_mbtiles_builder_roundtrip_with_offline_tile_server(tmp_path: Path) -> None:
    lat, lon = 13.7563, 100.5018
    bbox = compute_bbox(lat, lon, radius_km=3.0)
    tiles = enumerate_tiles(bbox, min_zoom=12, max_zoom=12)
    assert len(tiles) >= 1

    z, x, y = latlon_to_tile_xy(lat, lon, 12), None, None
    tx, ty = latlon_to_tile_xy(lat, lon, 12)
    assert (12, tx, ty) in tiles

    mb_path = tmp_path / "bkk_roundtrip.mbtiles"
    conn = create_mbtiles_db(
        output_path=mb_path,
        name="Bangkok Test Offline",
        fmt="png",
        bbox=bbox,
        center=(lon, lat, 12),
        min_zoom=12,
        max_zoom=12,
    )
    insert_tile_xyz(conn, 12, tx, ty, TINY_PNG)
    conn.commit()
    existing = get_existing_xyz_tiles(conn)
    assert (12, tx, ty) in existing
    conn.close()

    # Verify OfflineTileServer reads the exact tile back (confirming TMS Y-flip matches!)
    srv = OfflineTileServer(mbtiles_path=str(mb_path), cache_dir=str(tmp_path / "cache"), allow_online_fetch=False)
    try:
        data, ctype, src = await srv.get_tile(12, tx, ty)
        assert src == "mbtiles"
        assert ctype == "image/png"
        assert data == TINY_PNG
    finally:
        await srv.close()


def test_mbtiles_cli_dry_run(capsys: pytest.CaptureFixture[str]) -> None:
    rc = mbtiles_main(["--preset", "bangkok", "--radius-km", "8", "--min-zoom", "10", "--max-zoom", "12", "--dry-run"])
    assert rc == 0
    out = capsys.readouterr().out
    assert "[DRY-RUN]" in out
    assert "Bangkok Metro" in out


def test_preflight_checks_and_cert_validation(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    # 1. Core packages check
    pkg_res = check_python_packages("all")
    assert pkg_res.status == "PASS"

    # 2. Offline map check (WARN when empty, PASS once .mbtiles exists)
    assert check_offline_maps({}, base_dir=tmp_path).status == "WARN"
    (tmp_path / "data" / "maps").mkdir(parents=True)
    (tmp_path / "data" / "maps" / "test.mbtiles").write_bytes(b"sqlite-placeholder")
    assert check_offline_maps({}, base_dir=tmp_path).status == "PASS"

    # 3. TAK cert check (SKIP when disabled, FAIL when enabled & missing, PASS with valid PEM)
    assert check_tak_certs({}, base_dir=tmp_path).status == "SKIP"
    assert check_tak_certs({"atak": {"tak_server_enabled": True}}, base_dir=tmp_path).status == "FAIL"

    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    subj = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "kraken-df-test")])
    now = datetime.now(timezone.utc)
    cert = (
        x509.CertificateBuilder()
        .subject_name(subj)
        .issuer_name(subj)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(now - timedelta(days=1))
        .not_valid_after(now + timedelta(days=90))
        .sign(key, hashes.SHA256())
    )
    cert_file = tmp_path / "certs" / "tak" / "client.pem"
    cert_file.parent.mkdir(parents=True, exist_ok=True)
    cert_file.write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    cert_res = check_tak_certs({"atak": {"tak_server_enabled": True}}, base_dir=tmp_path)
    assert cert_res.status == "PASS"
    assert "kraken-df-test" in cert_res.detail

    # 4. End-to-end run_preflight & CLI --json output
    results = asyncio.run(run_preflight(mode="server", server_url="http://127.0.0.1:19999", base_dir=tmp_path))
    assert any(r.name == "Python Dependencies" and r.status == "PASS" for r in results)

    rc = preflight_main(["--mode", "server", "--server-url", "http://127.0.0.1:19999", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert "results" in payload and len(payload["results"]) >= 4


def test_deploy_bash_scripts_syntax() -> None:
    repo_root = Path(__file__).resolve().parent.parent
    for script in ("deploy/install_server.sh", "deploy/install_pi.sh", "deploy/setup_gps_timesync.sh"):
        res = subprocess.run(["bash", "-n", str(repo_root / script)], capture_output=True, text=True)
        assert res.returncode == 0, f"Bash syntax error in {script}: {res.stderr}"
