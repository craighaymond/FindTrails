from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET
import zipfile
from pathlib import Path

import gpxpy
import gpxpy.gpx

from app.devices import fit_bytes_to_gpx
from app.url_safety import MAX_IMPORT_BYTES, MAX_KMZ_DECOMPRESSED_BYTES

SUPPORTED_IMPORT_EXTS = {".gpx", ".kml", ".kmz", ".geojson", ".json", ".fit", ".tcx"}


def _kml_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    root = ET.fromstring(data)
    name = ""
    segments: list[list[tuple[float, float, float | None]]] = []
    waypoints: list[tuple[float, float, float | None, str]] = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag == "name" and not name and elem.text and elem.text.strip():
            name = elem.text.strip()
        elif tag == "LineString":
            for sub in elem.iter():
                if sub.tag.split("}")[-1] == "coordinates" and sub.text:
                    pts = []
                    for tok in sub.text.strip().split():
                        parts = tok.split(",")
                        if len(parts) >= 2:
                            lon, lat = float(parts[0]), float(parts[1])
                            ele = float(parts[2]) if len(parts) >= 3 and parts[2] else None
                            pts.append((lat, lon, ele))
                    if len(pts) >= 2:
                        segments.append(pts)
        elif tag == "Track":
            # Google Earth gx:Track
            pts = []
            for sub in elem:
                if sub.tag.split("}")[-1] == "coord" and sub.text:
                    parts = sub.text.strip().split()
                    if len(parts) >= 2:
                        lon, lat = float(parts[0]), float(parts[1])
                        ele = float(parts[2]) if len(parts) >= 3 else None
                        pts.append((lat, lon, ele))
            if len(pts) >= 2:
                segments.append(pts)
        elif tag == "Placemark":
            pm_name = ""
            for child in elem:
                ctag = child.tag.split("}")[-1]
                if ctag == "name" and child.text:
                    pm_name = child.text.strip()
                elif ctag == "Point":
                    for sub in child.iter():
                        if sub.tag.split("}")[-1] == "coordinates" and sub.text:
                            parts = sub.text.strip().split()[0].split(",")
                            if len(parts) >= 2:
                                lon, lat = float(parts[0]), float(parts[1])
                                ele = float(parts[2]) if len(parts) >= 3 and parts[2] else None
                                waypoints.append((lat, lon, ele, pm_name or "Waypoint"))

    if not segments and not waypoints:
        raise ValueError("KML file contains no trail lines or waypoints.")

    final_name = name or Path(fallback_name).stem
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (KML Import)"
    gpx.name = final_name
    if segments:
        trk = gpxpy.gpx.GPXTrack(name=final_name)
        gpx.tracks.append(trk)
        for seg_pts in segments:
            seg = gpxpy.gpx.GPXTrackSegment()
            for lat, lon, ele in seg_pts:
                seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele))
            trk.segments.append(seg)
    for lat, lon, ele, wname in waypoints:
        gpx.waypoints.append(gpxpy.gpx.GPXWaypoint(latitude=lat, longitude=lon, elevation=ele, name=wname))

    return gpx.to_xml().encode("utf-8"), f"{final_name}.gpx"


def _kmz_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        kml_names = [n for n in zf.namelist() if n.lower().endswith(".kml")]
        if not kml_names:
            raise ValueError("KMZ archive contains no .kml file.")
        info = zf.getinfo(kml_names[0])
        if info.file_size > MAX_KMZ_DECOMPRESSED_BYTES:
            raise ValueError(
                f"KMZ contents are too large when decompressed "
                f"({info.file_size / 1e6:.0f} MB; limit is "
                f"{MAX_KMZ_DECOMPRESSED_BYTES // (1024 * 1024)} MB)."
            )
        # Stream with a hard cap too: header sizes can lie.
        chunks: list[bytes] = []
        total = 0
        with zf.open(info) as fh:
            while True:
                chunk = fh.read(65536)
                if not chunk:
                    break
                total += len(chunk)
                if total > MAX_KMZ_DECOMPRESSED_BYTES:
                    raise ValueError(
                        "KMZ contents exceeded the "
                        f"{MAX_KMZ_DECOMPRESSED_BYTES // (1024 * 1024)} MB decompressed limit."
                    )
                chunks.append(chunk)
        kml_bytes = b"".join(chunks)
    return _kml_bytes_to_gpx(kml_bytes, fallback_name)


def _geojson_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    obj = json.loads(data.decode("utf-8-sig"))
    name = ""
    segments: list[list[tuple[float, float, float | None]]] = []
    waypoints: list[tuple[float, float, float | None, str]] = []

    def _consume_geom(geom: dict, props: dict | None = None) -> None:
        nonlocal name
        if not isinstance(geom, dict):
            return
        if props and not name:
            for k in ("name", "title", "Name", "TRLNAME", "trail_name"):
                if props.get(k):
                    name = str(props[k]).strip()
                    break
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "LineString" and isinstance(coords, list):
            pts = [
                (float(c[1]), float(c[0]), float(c[2]) if len(c) >= 3 and c[2] is not None else None)
                for c in coords
                if len(c) >= 2
            ]
            if len(pts) >= 2:
                segments.append(pts)
        elif gtype == "MultiLineString" and isinstance(coords, list):
            for line in coords:
                pts = [
                    (float(c[1]), float(c[0]), float(c[2]) if len(c) >= 3 and c[2] is not None else None)
                    for c in line
                    if len(c) >= 2
                ]
                if len(pts) >= 2:
                    segments.append(pts)
        elif gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
            wname = str((props or {}).get("name") or "Waypoint")
            ele = float(coords[2]) if len(coords) >= 3 and coords[2] is not None else None
            waypoints.append((float(coords[1]), float(coords[0]), ele, wname))
        elif gtype == "GeometryCollection":
            for g in geom.get("geometries") or []:
                _consume_geom(g, props)

    otype = obj.get("type")
    if otype == "FeatureCollection":
        for feat in obj.get("features") or []:
            _consume_geom(feat.get("geometry") or {}, feat.get("properties") or {})
    elif otype == "Feature":
        _consume_geom(obj.get("geometry") or {}, obj.get("properties") or {})
    else:
        _consume_geom(obj, {})

    if not segments and not waypoints:
        raise ValueError("GeoJSON contains no LineString or Point coordinates.")

    final_name = name or Path(fallback_name).stem
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (GeoJSON Import)"
    gpx.name = final_name
    if segments:
        trk = gpxpy.gpx.GPXTrack(name=final_name)
        gpx.tracks.append(trk)
        for seg_pts in segments:
            seg = gpxpy.gpx.GPXTrackSegment()
            for lat, lon, ele in seg_pts:
                seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele))
            trk.segments.append(seg)
    for lat, lon, ele, wname in waypoints:
        gpx.waypoints.append(gpxpy.gpx.GPXWaypoint(latitude=lat, longitude=lon, elevation=ele, name=wname))

    return gpx.to_xml().encode("utf-8"), f"{final_name}.gpx"


def _tcx_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    root = ET.fromstring(data)
    name = ""
    pts: list[tuple[float, float, float | None]] = []

    for elem in root.iter():
        tag = elem.tag.split("}")[-1]
        if tag == "Name" and not name and elem.text and elem.text.strip():
            name = elem.text.strip()
        elif tag == "Trackpoint":
            lat = lon = ele = None
            for sub in elem.iter():
                stag = sub.tag.split("}")[-1]
                if stag == "LatitudeDegrees" and sub.text:
                    lat = float(sub.text)
                elif stag == "LongitudeDegrees" and sub.text:
                    lon = float(sub.text)
                elif stag == "AltitudeMeters" and sub.text:
                    ele = float(sub.text)
            if lat is not None and lon is not None:
                pts.append((lat, lon, ele))

    if len(pts) < 2:
        raise ValueError("TCX file contains fewer than 2 GPS points.")

    final_name = name or Path(fallback_name).stem
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (TCX Import)"
    gpx.name = final_name
    trk = gpxpy.gpx.GPXTrack(name=final_name)
    gpx.tracks.append(trk)
    seg = gpxpy.gpx.GPXTrackSegment()
    for lat, lon, ele in pts:
        seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele))
    trk.segments.append(seg)
    return gpx.to_xml().encode("utf-8"), f"{final_name}.gpx"


def convert_any_to_gpx(data: bytes, filename: str) -> tuple[bytes, str]:
    """Convert .gpx, .kml, .kmz, .geojson, .fit, or .tcx bytes into clean GPX 1.1 bytes."""
    if len(data) > MAX_IMPORT_BYTES:
        raise ValueError(
            f"Trail file is too large ({len(data) / 1e6:.0f} MB; limit is "
            f"{MAX_IMPORT_BYTES // (1024 * 1024)} MB)."
        )
    ext = Path(filename).suffix.lower()
    if ext == ".gpx":
        return data, filename
    if ext == ".kml":
        return _kml_bytes_to_gpx(data, filename)
    if ext == ".kmz":
        return _kmz_bytes_to_gpx(data, filename)
    if ext in (".geojson", ".json"):
        return _geojson_bytes_to_gpx(data, filename)
    if ext == ".fit":
        return fit_bytes_to_gpx(data, fallback_name=filename)
    if ext == ".tcx":
        return _tcx_bytes_to_gpx(data, filename)
    raise ValueError(f"Unsupported trail format '{ext}'. Supported: GPX, KML, KMZ, GeoJSON, FIT, TCX.")


def export_gpx_as_kml(gpx_bytes: bytes, trail_name: str) -> bytes:
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig", errors="replace"))
    kml = ET.Element("kml", xmlns="http://www.opengis.net/kml/2.2")
    doc = ET.SubElement(kml, "Document")
    ET.SubElement(doc, "name").text = trail_name

    style = ET.SubElement(doc, "Style", id="trailLine")
    ls = ET.SubElement(style, "LineStyle")
    ET.SubElement(ls, "color").text = "ff2b6bff"
    ET.SubElement(ls, "width").text = "4"

    for trk in gpx.tracks:
        for idx, seg in enumerate(trk.segments):
            if not seg.points:
                continue
            pm = ET.SubElement(doc, "Placemark")
            ET.SubElement(pm, "name").text = trail_name if idx == 0 else f"{trail_name} (Seg {idx + 1})"
            ET.SubElement(pm, "styleUrl").text = "#trailLine"
            line = ET.SubElement(pm, "LineString")
            ET.SubElement(line, "tessellate").text = "1"
            coords = " ".join(
                f"{p.longitude:.6f},{p.latitude:.6f},{p.elevation if p.elevation is not None else 0:.1f}"
                for p in seg.points
            )
            ET.SubElement(line, "coordinates").text = coords

    for wp in gpx.waypoints:
        pm = ET.SubElement(doc, "Placemark")
        ET.SubElement(pm, "name").text = wp.name or "Waypoint"
        pt = ET.SubElement(pm, "Point")
        ET.SubElement(pt, "coordinates").text = (
            f"{wp.longitude:.6f},{wp.latitude:.6f},{wp.elevation if wp.elevation is not None else 0:.1f}"
        )

    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="utf-8")


def export_gpx_as_geojson(gpx_bytes: bytes, trail_name: str) -> bytes:
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig", errors="replace"))
    features = []
    lines = []
    for trk in gpx.tracks:
        for seg in trk.segments:
            if len(seg.points) >= 2:
                lines.append(
                    [
                        [round(p.longitude, 6), round(p.latitude, 6)]
                        + ([round(p.elevation, 1)] if p.elevation is not None else [])
                        for p in seg.points
                    ]
                )
    if lines:
        geom = (
            {"type": "LineString", "coordinates": lines[0]}
            if len(lines) == 1
            else {"type": "MultiLineString", "coordinates": lines}
        )
        features.append({"type": "Feature", "properties": {"name": trail_name}, "geometry": geom})
    for wp in gpx.waypoints:
        features.append(
            {
                "type": "Feature",
                "properties": {"name": wp.name or "Waypoint"},
                "geometry": {"type": "Point", "coordinates": [round(wp.longitude, 6), round(wp.latitude, 6)]},
            }
        )
    return json.dumps({"type": "FeatureCollection", "features": features}, indent=2).encode("utf-8")
