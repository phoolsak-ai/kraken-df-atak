"""Mission Recorder, Replay loader, and KML/KMZ Exporter for Google Earth & ATAK Overlays."""

from __future__ import annotations

from datetime import datetime, timezone
import io
import json
from pathlib import Path
import re
import time
from typing import Any, Optional
import uuid
from xml.etree import ElementTree as ET
import zipfile

from kraken_df.fusion.geo import ellipse_polygon_wgs84
from kraken_df.fusion.mgrs import wgs84_to_mgrs
from kraken_df.models import AlertEvent, StationStatus, TargetTrack

MISSION_ID_RE = re.compile(r"^msn-[0-9A-Za-z_-]{4,64}$")


def build_kml_document(
    name: str,
    stations: list[dict[str, Any]],
    tracks: list[dict[str, Any]],
) -> str:
    """Build standard KML 2.2 XML containing Stations, Target Tracks/Trails, and 95% Error Ellipses."""
    kml = ET.Element("kml", {"xmlns": "http://www.opengis.net/kml/2.2"})
    doc = ET.SubElement(kml, "Document")
    ET.SubElement(doc, "name").text = name

    # Styles (KML colors are aabbggrr)
    st_style = ET.SubElement(doc, "Style", {"id": "stationStyle"})
    ic = ET.SubElement(st_style, "IconStyle")
    ET.SubElement(ic, "color").text = "ff99d334"
    ET.SubElement(ic, "scale").text = "1.1"

    trk_style = ET.SubElement(doc, "Style", {"id": "targetStyle"})
    tic = ET.SubElement(trk_style, "IconStyle")
    ET.SubElement(tic, "color").text = "ff4444ef"
    ET.SubElement(tic, "scale").text = "1.2"
    tls = ET.SubElement(trk_style, "LineStyle")
    ET.SubElement(tls, "color").text = "cc1673f9"
    ET.SubElement(tls, "width").text = "3"

    ell_style = ET.SubElement(doc, "Style", {"id": "ellipseStyle"})
    els = ET.SubElement(ell_style, "LineStyle")
    ET.SubElement(els, "color").text = "dd1673f9"
    ET.SubElement(els, "width").text = "2"
    eps = ET.SubElement(ell_style, "PolyStyle")
    ET.SubElement(eps, "color").text = "381673f9"

    # Folder 1: DF Stations
    f_stations = ET.SubElement(doc, "Folder")
    ET.SubElement(f_stations, "name").text = "KrakenSDR DF Stations"
    for st in stations:
        pm = ET.SubElement(f_stations, "Placemark")
        ET.SubElement(pm, "name").text = str(st.get("callsign", st.get("station_id", "STATION")))
        ET.SubElement(pm, "styleUrl").text = "#stationStyle"
        lat, lon = float(st["lat"]), float(st["lon"])
        mgrs = st.get("mgrs") or wgs84_to_mgrs(lat, lon)
        ET.SubElement(pm, "description").text = (
            f"Station ID: {st.get('station_id')} ({st.get('mode', 'fixed')})\n"
            f"Lat/Lon: {lat:.6f}, {lon:.6f}\n"
            f"MGRS: {mgrs}\n"
            f"Freq: {st.get('freq_mhz', 0):.4f} MHz"
        )
        pt = ET.SubElement(pm, "Point")
        ET.SubElement(pt, "coordinates").text = f"{lon:.6f},{lat:.6f},{float(st.get('alt_m', 0.0)):.1f}"

    # Folder 2: Detected RF Targets & Trails
    f_targets = ET.SubElement(doc, "Folder")
    ET.SubElement(f_targets, "name").text = "Detected RF Targets"
    f_ellipses = ET.SubElement(doc, "Folder")
    ET.SubElement(f_ellipses, "name").text = "95% Error Ellipses"

    for trk in tracks:
        lat, lon = float(trk["lat"]), float(trk["lon"])
        mgrs = trk.get("mgrs") or wgs84_to_mgrs(lat, lon)
        callsign = str(trk.get("callsign", trk.get("track_id", "TARGET")))
        ell = trk.get("ellipse") or {}
        cep_m = float(ell.get("cep_m", 0.0))

        pm = ET.SubElement(f_targets, "Placemark")
        ET.SubElement(pm, "name").text = callsign
        ET.SubElement(pm, "styleUrl").text = "#targetStyle"
        ET.SubElement(pm, "description").text = (
            f"Band: {trk.get('band', '')} | Freq: {float(trk.get('freq_mhz', 0.0)):.4f} MHz\n"
            f"Lat/Lon: {lat:.6f}, {lon:.6f}\n"
            f"MGRS: {mgrs}\n"
            f"95% CEP: ±{cep_m:.0f} m | GDOP: {trk.get('gdop', 0)} | Hits: {trk.get('hit_count', 1)}\n"
            f"Speed: {float(trk.get('speed_mps', 0.0)) * 3.6:.1f} km/h @ {float(trk.get('course_deg', 0.0)):.0f} deg"
        )
        pt = ET.SubElement(pm, "Point")
        ET.SubElement(pt, "coordinates").text = f"{lon:.6f},{lat:.6f},0"

        # Movement trail LineString
        hist = trk.get("history") or []
        if len(hist) >= 2:
            pm_line = ET.SubElement(f_targets, "Placemark")
            ET.SubElement(pm_line, "name").text = f"{callsign} Trail"
            ET.SubElement(pm_line, "styleUrl").text = "#targetStyle"
            ls = ET.SubElement(pm_line, "LineString")
            ET.SubElement(ls, "tessellate").text = "1"
            coords = " ".join(f"{float(p[1]):.6f},{float(p[0]):.6f},0" for p in hist)
            ET.SubElement(ls, "coordinates").text = coords

        # 95% Error Ellipse Polygon
        if ell.get("semi_major_m") and ell.get("semi_minor_m"):
            verts = ellipse_polygon_wgs84(
                lat,
                lon,
                max(float(ell["semi_major_m"]), 15.0),
                max(float(ell["semi_minor_m"]), 15.0),
                float(ell.get("angle_deg", 0.0)),
                num_points=28,
            )
            pm_ell = ET.SubElement(f_ellipses, "Placemark")
            ET.SubElement(pm_ell, "name").text = f"{callsign} 95% CEP (±{cep_m:.0f}m)"
            ET.SubElement(pm_ell, "styleUrl").text = "#ellipseStyle"
            poly = ET.SubElement(pm_ell, "Polygon")
            ET.SubElement(poly, "tessellate").text = "1"
            ob = ET.SubElement(poly, "outerBoundaryIs")
            lr = ET.SubElement(ob, "LinearRing")
            ET.SubElement(lr, "coordinates").text = " ".join(
                f"{v_lon:.6f},{v_lat:.6f},0" for v_lat, v_lon in verts
            )

    return '<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="unicode")


def build_kmz_bytes(kml_xml: str) -> bytes:
    """Package a KML XML document into a compressed KMZ archive (for ATAK / Google Earth)."""
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("doc.kml", kml_xml.encode("utf-8"))
    return buf.getvalue()


class MissionManager:
    """Records live RF DF sessions to JSON files for timeline Replay and KML/KMZ export."""

    def __init__(self, missions_dir: str = "data/missions", persist: bool = True) -> None:
        self.missions_dir = Path(missions_dir)
        self.persist = persist
        if self.persist:
            self.missions_dir.mkdir(parents=True, exist_ok=True)

        self.recording: bool = False
        self._active_id: Optional[str] = None
        self._active_name: str = ""
        self._started_at: Optional[datetime] = None
        self._started_mono: float = 0.0
        self._last_frame_mono: float = 0.0
        self._frames: list[dict[str, Any]] = []
        self._in_memory_missions: dict[str, dict[str, Any]] = {}
        self._summary_cache: dict[str, dict[str, Any]] = {}
        if self.persist:
            self._load_summary_cache()

    def _safe_mission_path(self, mission_id: str) -> Optional[Path]:
        """Validate mission_id format and guarantee resolved path stays inside missions_dir."""
        if not mission_id or not MISSION_ID_RE.match(mission_id):
            return None
        base_dir = self.missions_dir.resolve()
        candidate = (base_dir / f"{mission_id}.json").resolve()
        if candidate.parent != base_dir:
            return None
        return candidate

    def _load_summary_cache(self) -> None:
        self._summary_cache.clear()
        if not self.missions_dir.exists():
            return
        for fp in sorted(self.missions_dir.glob("msn-*.json"), reverse=True):
            try:
                raw = json.loads(fp.read_text(encoding="utf-8"))
                mid = str(raw.get("mission_id", ""))
                if mid and MISSION_ID_RE.match(mid):
                    self._summary_cache[mid] = {k: v for k, v in raw.items() if k != "frames"}
            except Exception:
                continue

    def start_recording(self, name: Optional[str] = None) -> dict[str, Any]:
        if self.recording:
            return self.status_dict()
        now = datetime.now(timezone.utc)
        self._active_id = f"msn-{now.strftime('%Y%m%d-%H%M%S')}-{uuid.uuid4().hex[:4]}"
        self._active_name = (name or "").strip() or f"Mission {now.strftime('%Y-%m-%d %H:%M UTC')}"
        self._started_at = now
        self._started_mono = time.monotonic()
        self._last_frame_mono = 0.0
        self._frames = []
        self.recording = True
        return self.status_dict()

    def record_frame(
        self,
        stations: list[StationStatus],
        tracks: list[TargetTrack],
        alerts: Optional[list[AlertEvent]] = None,
        force: bool = False,
    ) -> bool:
        if not self.recording:
            return False
        now_mono = time.monotonic()
        if not force and not alerts and (now_mono - self._last_frame_mono) < 0.45:
            return False
        if len(self._frames) >= 5000:
            return False

        self._last_frame_mono = now_mono
        frame = {
            "t_rel_sec": round(now_mono - self._started_mono, 2),
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "stations": [s.model_dump(mode="json") for s in stations],
            "tracks": [t.model_dump(mode="json") for t in tracks],
            "alerts": [a.model_dump(mode="json") for a in (alerts or [])],
        }
        self._frames.append(frame)
        return True

    def stop_recording(self) -> Optional[dict[str, Any]]:
        if not self.recording or not self._active_id:
            return None
        ended = datetime.now(timezone.utc)
        duration = round(time.monotonic() - self._started_mono, 2)

        track_ids: set[str] = set()
        alerts_total = 0
        for f in self._frames:
            for t in f.get("tracks", []):
                track_ids.add(str(t.get("track_id")))
            alerts_total += len(f.get("alerts", []))

        mission = {
            "mission_id": self._active_id,
            "name": self._active_name,
            "started_at": self._started_at.isoformat() if self._started_at else ended.isoformat(),
            "ended_at": ended.isoformat(),
            "duration_sec": duration,
            "frame_count": len(self._frames),
            "unique_tracks": len(track_ids),
            "alerts_count": alerts_total,
            "frames": self._frames,
        }

        summary = {k: v for k, v in mission.items() if k != "frames"}
        self._in_memory_missions[self._active_id] = mission
        self._summary_cache[self._active_id] = summary
        if self.persist:
            out_path = self._safe_mission_path(self._active_id)
            if out_path is not None:
                tmp_path = out_path.with_suffix(".json.tmp")
                tmp_path.write_text(json.dumps(mission, ensure_ascii=False), encoding="utf-8")
                tmp_path.replace(out_path)

        self.recording = False
        self._active_id = None
        self._frames = []
        return summary

    def list_missions(self) -> list[dict[str, Any]]:
        """Return cached mission summaries without touching disk on every WS broadcast."""
        return sorted(
            self._summary_cache.values(),
            key=lambda m: m.get("started_at", ""),
            reverse=True,
        )

    def get_mission(self, mission_id: str) -> Optional[dict[str, Any]]:
        if not mission_id or not MISSION_ID_RE.match(mission_id):
            return None
        if mission_id in self._in_memory_missions:
            return self._in_memory_missions[mission_id]
        if self.persist:
            fp = self._safe_mission_path(mission_id)
            if fp is not None and fp.exists():
                return json.loads(fp.read_text(encoding="utf-8"))
        return None

    def delete_mission(self, mission_id: str) -> bool:
        if not mission_id or not MISSION_ID_RE.match(mission_id):
            return False
        removed = mission_id in self._in_memory_missions or mission_id in self._summary_cache
        self._in_memory_missions.pop(mission_id, None)
        self._summary_cache.pop(mission_id, None)
        if self.persist:
            fp = self._safe_mission_path(mission_id)
            if fp is not None and fp.exists():
                fp.unlink()
                removed = True
        return removed

    def export_mission_kml(self, mission_id: str) -> Optional[str]:
        mission = self.get_mission(mission_id)
        if not mission:
            return None
        latest_stations: dict[str, dict[str, Any]] = {}
        latest_tracks: dict[str, dict[str, Any]] = {}
        for f in mission.get("frames", []):
            for st in f.get("stations", []):
                latest_stations[st["station_id"]] = st
            for trk in f.get("tracks", []):
                latest_tracks[trk["track_id"]] = trk
        return build_kml_document(
            name=mission.get("name", mission_id),
            stations=list(latest_stations.values()),
            tracks=list(latest_tracks.values()),
        )

    def status_dict(self) -> dict[str, Any]:
        return {
            "recording": self.recording,
            "active_mission_id": self._active_id,
            "active_name": self._active_name if self.recording else None,
            "frame_count": len(self._frames) if self.recording else 0,
            "duration_sec": round(time.monotonic() - self._started_mono, 1) if self.recording else 0.0,
            "saved_missions": self.list_missions()[:20],
        }
