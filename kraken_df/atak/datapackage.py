"""Automatic ATAK Data Package (.zip) and PKCS#12 (.p12/.pfx) mTLS loader for TAK Server.

Supports packages exported by:
  - Official TAK Server
  - OpenTAKServer
  - FreeTAKServer
"""

from __future__ import annotations

from dataclasses import dataclass, field
import io
import logging
import os
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Optional
from xml.etree import ElementTree as ET
import zipfile

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.serialization import pkcs12

logger = logging.getLogger("kraken_df.atak.datapackage")


@dataclass
class DataPackageImportResult:
    source_type: str  # "zip" or "p12"
    description: str = "TAK Server"
    host: Optional[str] = None
    port: Optional[int] = None
    use_tls: bool = True
    ca_cert_path: Optional[str] = None
    client_cert_path: Optional[str] = None
    client_key_path: Optional[str] = None
    client_subject_cn: Optional[str] = None
    client_not_after: Optional[str] = None
    ca_count: int = 0
    warnings: list[str] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "source_type": self.source_type,
            "description": self.description,
            "host": self.host,
            "port": self.port,
            "use_tls": self.use_tls,
            "ca_cert_path": self.ca_cert_path,
            "client_cert_path": self.client_cert_path,
            "client_key_path": self.client_key_path,
            "client_subject_cn": self.client_subject_cn,
            "client_not_after": self.client_not_after,
            "ca_count": self.ca_count,
            "warnings": self.warnings,
        }


def parse_connect_string(connect_str: str) -> tuple[Optional[str], Optional[int], bool]:
    """Parse ATAK connectString such as 'tak.example.com:8089:ssl' or '10.0.0.5:8087:tcp'."""
    raw = connect_str.strip()
    if not raw:
        return None, None, True

    # Handle URL-style schemes if present
    use_tls = True
    if raw.startswith("ssl://") or raw.startswith("tls://"):
        use_tls = True
        raw = raw.split("://", 1)[1]
    elif raw.startswith("tcp://"):
        use_tls = False
        raw = raw.split("://", 1)[1]

    parts = raw.split(":")
    if len(parts) >= 3:
        host = parts[0].strip()
        port = int(parts[1].strip())
        proto = parts[2].strip().lower()
        use_tls = proto in {"ssl", "tls", "quics"}
        return host, port, use_tls
    if len(parts) == 2:
        host = parts[0].strip()
        port = int(parts[1].strip())
        use_tls = port != 8087
        return host, port, use_tls
    return raw, 8089, use_tls


def parse_pref_xml(xml_text: str) -> dict[str, str]:
    """Extract relevant connection & cert keys from an ATAK .pref XML file."""
    out: dict[str, str] = {}
    root = ET.fromstring(xml_text)
    for pref in root.findall(".//preference"):
        pref_name = pref.attrib.get("name", "")
        for entry in pref.findall("entry"):
            key = entry.attrib.get("key", "").strip()
            val = (entry.text or "").strip()
            if not key or not val:
                continue
            # Prefer cot_streams keys (index 0) but also record app_preferences fallbacks
            if pref_name == "cot_streams" or key not in out:
                out[key] = val
    return out


def _extract_cert_metadata(cert: x509.Certificate) -> tuple[Optional[str], Optional[str]]:
    cn: Optional[str] = None
    try:
        attrs = cert.subject.get_attributes_for_oid(x509.NameOID.COMMON_NAME)
        if attrs:
            cn = str(attrs[0].value)
    except Exception:
        pass
    not_after: Optional[str] = None
    try:
        dt = getattr(cert, "not_valid_after_utc", None) or cert.not_valid_after
        not_after = dt.isoformat()
    except Exception:
        pass
    return cn, not_after


def _load_pkcs12_with_fallback(
    p12_bytes: bytes,
    passwords: list[Optional[str]],
) -> tuple[Optional[bytes], Optional[bytes], list[bytes], Optional[str], Optional[str]]:
    """Extract (client_cert_pem, client_key_pem, ca_cert_pems, cn, not_after) from PKCS#12 bytes.

    Uses Python cryptography first, and falls back to `openssl pkcs12 -legacy` for older
    Java Keytool / OpenSSL 1.x RC2/3DES encrypted TAK Server .p12 files.
    """
    dedup_pwds: list[Optional[str]] = []
    for p in passwords:
        if p not in dedup_pwds:
            dedup_pwds.append(p)

    last_err: Optional[Exception] = None
    for pwd in dedup_pwds:
        pwd_bytes = pwd.encode("utf-8") if pwd is not None else None
        try:
            key, cert, additional = pkcs12.load_key_and_certificates(p12_bytes, pwd_bytes)
            cert_pem: Optional[bytes] = None
            key_pem: Optional[bytes] = None
            ca_pems: list[bytes] = []
            cn: Optional[str] = None
            not_after: Optional[str] = None

            if cert is not None:
                cn, not_after = _extract_cert_metadata(cert)
                cert_pem = cert.public_bytes(serialization.Encoding.PEM)
            if key is not None:
                key_pem = key.private_bytes(
                    encoding=serialization.Encoding.PEM,
                    format=serialization.PrivateFormat.PKCS8,
                    encryption_algorithm=serialization.NoEncryption(),
                )
            for ca in additional or []:
                ca_pems.append(ca.public_bytes(serialization.Encoding.PEM))
            return cert_pem, key_pem, ca_pems, cn, not_after
        except Exception as exc:
            last_err = exc

    # Fallback: OpenSSL 3 `-legacy` provider for older TAK Server PBE-SHA1-RC2-40 .p12 bundles
    for pwd in dedup_pwds:
        pass_arg = f"pass:{pwd or ''}"
        try:
            with tempfile.NamedTemporaryFile(suffix=".p12", delete=False) as tf:
                tf.write(p12_bytes)
                tmp_path = tf.name
            try:
                key_proc = subprocess.run(
                    ["openssl", "pkcs12", "-in", tmp_path, "-nocerts", "-nodes", "-legacy", "-passin", pass_arg],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                cert_proc = subprocess.run(
                    ["openssl", "pkcs12", "-in", tmp_path, "-clcerts", "-nokeys", "-legacy", "-passin", pass_arg],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                ca_proc = subprocess.run(
                    ["openssl", "pkcs12", "-in", tmp_path, "-cacerts", "-nokeys", "-legacy", "-passin", pass_arg],
                    capture_output=True,
                    check=False,
                    timeout=10,
                )
                if cert_proc.returncode == 0 or ca_proc.returncode == 0:
                    key_pem = key_proc.stdout if b"PRIVATE KEY" in key_proc.stdout else None
                    cert_pem = cert_proc.stdout if b"BEGIN CERTIFICATE" in cert_proc.stdout else None
                    ca_pems = [ca_proc.stdout] if b"BEGIN CERTIFICATE" in ca_proc.stdout else []
                    cn, not_after = None, None
                    if cert_pem:
                        try:
                            parsed = x509.load_pem_x509_certificate(cert_pem)
                            cn, not_after = _extract_cert_metadata(parsed)
                        except Exception:
                            pass
                    if cert_pem or key_pem or ca_pems:
                        return cert_pem, key_pem, ca_pems, cn, not_after
            finally:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        except Exception as exc:
            last_err = exc

    raise ValueError(f"Failed to decrypt PKCS#12 (.p12) file — check password ({last_err})")


def _find_zip_member(zf: zipfile.ZipFile, hint: Optional[str]) -> Optional[str]:
    if not hint:
        return None
    norm_hint = hint.replace("\\", "/").lstrip("./").lower()
    base_hint = Path(norm_hint).name
    names = [n for n in zf.namelist() if not n.endswith("/")]

    # Exact match
    for n in names:
        if n.replace("\\", "/").lstrip("./").lower() == norm_hint:
            return n
    # Suffix match (e.g. 'cert/user.p12' vs 'certs/user.p12' or 'user.p12')
    for n in names:
        if n.replace("\\", "/").lower().endswith("/" + base_hint) or n.lower() == base_hint:
            return n
    return None


def _write_secure_file(path: Path, content: bytes, private: bool = False) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(content)
    if private:
        try:
            os.chmod(path, 0o600)
        except OSError:
            pass
    return str(path.resolve())


def extract_p12_bundle(
    client_p12_bytes: bytes,
    output_dir: str | Path = "certs/tak",
    password: Optional[str] = None,
    ca_bytes: Optional[bytes] = None,
    ca_filename: Optional[str] = None,
    ca_password: Optional[str] = None,
    host: Optional[str] = None,
    port: Optional[int] = None,
    use_tls: bool = True,
) -> DataPackageImportResult:
    """Extract standalone client .p12/.pfx (and optional CA .p12/.pem) into PEM files for mTLS."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    pwds: list[Optional[str]] = []
    if password is not None:
        pwds.append(password)
    pwds.extend(["atakatak", "", None])

    cert_pem, key_pem, bundled_cas, cn, not_after = _load_pkcs12_with_fallback(client_p12_bytes, pwds)
    if not cert_pem or not key_pem:
        raise ValueError("Client .p12 file did not contain both a client certificate and private key")

    ca_pems: list[bytes] = list(bundled_cas)
    if ca_bytes:
        if b"BEGIN CERTIFICATE" in ca_bytes:
            ca_pems.append(ca_bytes)
        else:
            ca_pwds: list[Optional[str]] = []
            if ca_password is not None:
                ca_pwds.append(ca_password)
            if password is not None:
                ca_pwds.append(password)
            ca_pwds.extend(["atakatak", "", None])
            c_cert, _, c_add, _, _ = _load_pkcs12_with_fallback(ca_bytes, ca_pwds)
            if c_cert:
                ca_pems.append(c_cert)
            ca_pems.extend(c_add)

    res = DataPackageImportResult(
        source_type="p12",
        description=f"mTLS Cert ({cn or 'client'})",
        host=host,
        port=port,
        use_tls=use_tls,
        client_subject_cn=cn,
        client_not_after=not_after,
    )
    res.client_cert_path = _write_secure_file(out_dir / "client.pem", cert_pem)
    res.client_key_path = _write_secure_file(out_dir / "client.key", key_pem, private=True)

    if ca_pems:
        res.ca_cert_path = _write_secure_file(out_dir / "ca.pem", b"\n".join(ca_pems))
        res.ca_count = len(ca_pems)
    else:
        res.warnings.append("No CA truststore certificate found; server certificate verification disabled.")

    return res


def extract_atak_data_package(
    zip_bytes: bytes,
    output_dir: str | Path = "certs/tak",
    password_override: Optional[str] = None,
) -> DataPackageImportResult:
    """Extract TAK Server connection info & mTLS PEM certificates from an ATAK Data Package (.zip)."""
    out_dir = Path(output_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    if not zipfile.is_zipfile(io.BytesIO(zip_bytes)):
        raise ValueError("Uploaded file is not a valid ZIP ATAK Data Package")

    with zipfile.ZipFile(io.BytesIO(zip_bytes), "r") as zf:
        names = [n for n in zf.namelist() if not n.endswith("/")]

        # 1. Parse all .pref XML files
        prefs: dict[str, str] = {}
        for name in names:
            if name.lower().endswith(".pref"):
                try:
                    parsed = parse_pref_xml(zf.read(name).decode("utf-8", errors="ignore"))
                    prefs.update(parsed)
                except Exception as exc:
                    logger.warning("Failed parsing .pref %s: %s", name, exc)

        connect_str = prefs.get("connectString0") or prefs.get("connectString") or ""
        host, port, use_tls = parse_connect_string(connect_str)
        description = prefs.get("description0") or prefs.get("description") or "TAK Server"

        client_loc = prefs.get("certificateLocation0") or prefs.get("certificateLocation")
        ca_loc = prefs.get("caLocation0") or prefs.get("caLocation")
        client_pwd_pref = prefs.get("clientPassword0") or prefs.get("clientPassword")
        ca_pwd_pref = prefs.get("caPassword0") or prefs.get("caPassword")

        client_member = _find_zip_member(zf, client_loc)
        ca_member = _find_zip_member(zf, ca_loc)

        # Fallback auto-discovery of .p12/.pfx/.pem files when .pref omits paths
        p12_members = [n for n in names if n.lower().endswith((".p12", ".pfx"))]
        pem_members = [n for n in names if n.lower().endswith((".pem", ".crt", ".cer"))]

        client_pwds = [password_override, client_pwd_pref, "atakatak", "", None]
        ca_pwds = [password_override, ca_pwd_pref, client_pwd_pref, "atakatak", "", None]

        client_cert_pem: Optional[bytes] = None
        client_key_pem: Optional[bytes] = None
        ca_pems: list[bytes] = []
        cn: Optional[str] = None
        not_after: Optional[str] = None
        warnings: list[str] = []

        # Extract explicitly referenced client .p12 first
        if client_member:
            c_pem, k_pem, extra_cas, cn, not_after = _load_pkcs12_with_fallback(
                zf.read(client_member), client_pwds
            )
            client_cert_pem = c_pem
            client_key_pem = k_pem
            ca_pems.extend(extra_cas)

        # Extract explicitly referenced CA truststore
        if ca_member and ca_member != client_member:
            raw_ca = zf.read(ca_member)
            if b"BEGIN CERTIFICATE" in raw_ca:
                ca_pems.append(raw_ca)
            else:
                ca_c, _, ca_extra, _, _ = _load_pkcs12_with_fallback(raw_ca, ca_pwds)
                if ca_c:
                    ca_pems.append(ca_c)
                ca_pems.extend(ca_extra)

        # Auto-inspect any remaining .p12 files if client or CA is still missing
        for member in p12_members:
            if member in {client_member, ca_member}:
                continue
            try:
                c_pem, k_pem, extra_cas, m_cn, m_exp = _load_pkcs12_with_fallback(
                    zf.read(member), client_pwds if not client_key_pem else ca_pwds
                )
                if k_pem and c_pem and not client_key_pem:
                    client_cert_pem = c_pem
                    client_key_pem = k_pem
                    cn = m_cn
                    not_after = m_exp
                    ca_pems.extend(extra_cas)
                else:
                    if c_pem:
                        ca_pems.append(c_pem)
                    ca_pems.extend(extra_cas)
            except Exception as exc:
                warnings.append(f"Skipped {Path(member).name}: {exc}")

        # Include standalone CA .pem/.crt if present and no CA extracted yet
        if not ca_pems:
            for member in pem_members:
                raw = zf.read(member)
                if b"BEGIN CERTIFICATE" in raw:
                    ca_pems.append(raw)

        res = DataPackageImportResult(
            source_type="zip",
            description=description,
            host=host,
            port=port,
            use_tls=use_tls,
            client_subject_cn=cn,
            client_not_after=not_after,
            warnings=warnings,
        )

        if client_cert_pem and client_key_pem:
            res.client_cert_path = _write_secure_file(out_dir / "client.pem", client_cert_pem)
            res.client_key_path = _write_secure_file(out_dir / "client.key", client_key_pem, private=True)
        elif use_tls:
            res.warnings.append("No client certificate/private key (.p12) found in Data Package.")

        if ca_pems:
            # Deduplicate identical PEM blocks
            unique_cas = list(dict.fromkeys(p.strip() for p in ca_pems if p.strip()))
            res.ca_cert_path = _write_secure_file(out_dir / "ca.pem", b"\n".join(unique_cas) + b"\n")
            res.ca_count = len(unique_cas)
        elif use_tls:
            res.warnings.append("No CA truststore found in Data Package.")

        if not host:
            res.warnings.append("No TAK Server host/connectString found in .pref file; please enter host manually.")

        return res
