from __future__ import annotations

import io
import json
import xml.etree.ElementTree as ET
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import gpxpy
import gpxpy.gpx

from app.devices import fit_bytes_to_gpx
from app.gpx_utils import validate_coordinate
from app.url_safety import MAX_IMPORT_BYTES, MAX_KMZ_DECOMPRESSED_BYTES

SUPPORTED_IMPORT_EXTS = {".gpx", ".kml", ".kmz", ".geojson", ".json", ".fit", ".tcx"}

# Format-fidelity notes (what survives a round-trip):
# - GPX: tracks, routes, waypoints, elevation, timestamps, HR extensions.
# - KML: tracks (gx:Track when timestamps exist, else LineString), routes
#   (LineString placemark tagged kind=route in ExtendedData), waypoints
#   with elevation. Heart rate has no KML representation and is dropped
#   on KML export (surfaced via export_warnings()).
# - GeoJSON: tracks/routes as LineString features (properties.kind),
#   timestamps in properties.coordinateProperties.times, waypoint
#   elevation as the third coordinate. Heart rate is dropped on export.
# - TCX import: timestamps and heart rate preserved into GPX.
# Point tuple: (lat, lon, ele|None, time|None, hr|None)
_Point = tuple[float, float, "float | None", "datetime | None", "float | None"]

_GPXTPX_NS = "http://www.garmin.com/xmlschemas/TrackPointExtension/v1"
_KML_NS = "http://www.opengis.net/kml/2.2"
_GX_NS = "http://www.google.com/kml/ext/2.2"


def _parse_time(text: str | None) -> datetime | None:
    if not text or not str(text).strip():
        return None
    raw = str(text).strip()
    try:
        dt = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


def _fmt_time(dt: datetime) -> str:
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _make_point(lat: float, lon: float, ele, when, hr) -> gpxpy.gpx.GPXTrackPoint:
    pt = gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele, time=when)
    if hr is not None:
        # gpxpy prints extension tags verbatim; use the prefixed form and
        # declare xmlns:gpxtpx on the root (see _build_gpx).
        wrapper = ET.Element("gpxtpx:TrackPointExtension")
        ext = ET.SubElement(wrapper, "gpxtpx:hr")
        ext.text = str(int(hr)) if float(hr).is_integer() else str(hr)
        pt.extensions.append(wrapper)
    return pt


def _build_gpx(
    name: str,
    creator: str,
    segments: list[list[_Point]],
    routes: list[tuple[str, list[_Point]]],
    waypoints: list[tuple[float, float, float | None, str]],
) -> bytes:
    gpx = gpxpy.gpx.GPX()
    gpx.creator = creator
    gpx.name = name
    if any(pt[4] is not None for seg in segments for pt in seg):
        gpx.nsmap["gpxtpx"] = _GPXTPX_NS
    if segments:
        trk = gpxpy.gpx.GPXTrack(name=name)
        gpx.tracks.append(trk)
        for seg_pts in segments:
            seg = gpxpy.gpx.GPXTrackSegment()
            for lat, lon, ele, when, hr in seg_pts:
                seg.points.append(_make_point(lat, lon, ele, when, hr))
            trk.segments.append(seg)
    for route_name, route_pts in routes:
        rte = gpxpy.gpx.GPXRoute(name=route_name or name)
        for lat, lon, ele, when, hr in route_pts:
            rte.points.append(
                gpxpy.gpx.GPXRoutePoint(latitude=lat, longitude=lon, elevation=ele, time=when)
            )
        gpx.routes.append(rte)
    for lat, lon, ele, wname in waypoints:
        gpx.waypoints.append(
            gpxpy.gpx.GPXWaypoint(latitude=lat, longitude=lon, elevation=ele, name=wname)
        )
    return gpx.to_xml().encode("utf-8")


def _tag(elem: ET.Element) -> str:
    return elem.tag.split("}")[-1] if isinstance(elem.tag, str) else ""


def _kml_coordinates(text: str) -> list[_Point]:
    pts: list[_Point] = []
    for tok in text.strip().split():
        parts = tok.split(",")
        if len(parts) >= 2:
            lon, lat = float(parts[0]), float(parts[1])
            ele = float(parts[2]) if len(parts) >= 3 and parts[2] else None
            validate_coordinate(lat, lon, "KML coordinate")
            pts.append((lat, lon, ele, None, None))
    return pts


def _kml_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    from app.security import reject_xml_entities

    reject_xml_entities(data)
    root = ET.fromstring(data)
    name = ""
    segments: list[list[_Point]] = []
    routes: list[tuple[str, list[_Point]]] = []
    waypoints: list[tuple[float, float, float | None, str]] = []
    seen_line_ids: set[int] = set()

    def consume_linestring(elem: ET.Element, kind: str, pm_name: str) -> None:
        if id(elem) in seen_line_ids:
            return
        seen_line_ids.add(id(elem))
        for sub in elem.iter():
            if _tag(sub) == "coordinates" and sub.text:
                pts = _kml_coordinates(sub.text)
                if len(pts) >= 2:
                    if kind == "route":
                        routes.append((pm_name, pts))
                    else:
                        segments.append(pts)

    def consume_gx_track(elem: ET.Element, kind: str, pm_name: str) -> None:
        if id(elem) in seen_line_ids:
            return
        seen_line_ids.add(id(elem))
        whens: list[datetime | None] = []
        coords: list[tuple[float, float, float | None]] = []
        for sub in elem:
            stag = _tag(sub)
            if stag == "when" and sub.text:
                whens.append(_parse_time(sub.text))
            elif stag == "coord" and sub.text:
                parts = sub.text.strip().split()
                if len(parts) >= 2:
                    lon, lat = float(parts[0]), float(parts[1])
                    ele = float(parts[2]) if len(parts) >= 3 else None
                    validate_coordinate(lat, lon, "KML gx:coord")
                    coords.append((lat, lon, ele))
        pts: list[_Point] = [
            (lat, lon, ele, whens[i] if i < len(whens) else None, None)
            for i, (lat, lon, ele) in enumerate(coords)
        ]
        if len(pts) >= 2:
            if kind == "route":
                routes.append((pm_name, pts))
            else:
                segments.append(pts)

    for elem in root.iter():
        tag = _tag(elem)
        if tag == "name" and not name and elem.text and elem.text.strip():
            name = elem.text.strip()
        elif tag == "Placemark":
            pm_name = ""
            kind = ""
            for child in elem:
                ctag = _tag(child)
                if ctag == "name" and child.text:
                    pm_name = child.text.strip()
                elif ctag == "ExtendedData":
                    for data_el in child.iter():
                        if _tag(data_el) == "Data" and data_el.get("name") == "kind":
                            for v in data_el:
                                if _tag(v) == "value" and v.text:
                                    kind = v.text.strip().lower()
                elif ctag == "Point":
                    for sub in child.iter():
                        if _tag(sub) == "coordinates" and sub.text:
                            pts = _kml_coordinates(sub.text.split()[0])
                            if pts:
                                lat, lon, ele, _t, _h = pts[0]
                                waypoints.append((lat, lon, ele, pm_name or "Waypoint"))
                elif ctag == "LineString":
                    consume_linestring(child, kind, pm_name)
                elif ctag == "Track":
                    consume_gx_track(child, kind, pm_name)
                elif ctag in ("MultiGeometry", "MultiTrack"):
                    for sub in child.iter():
                        if _tag(sub) == "LineString":
                            consume_linestring(sub, kind, pm_name)
                        elif _tag(sub) == "Track":
                            consume_gx_track(sub, kind, pm_name)
    # Bare LineString/gx:Track outside any Placemark.
    for elem in root.iter():
        if _tag(elem) == "LineString":
            consume_linestring(elem, "", name)
        elif _tag(elem) == "Track":
            consume_gx_track(elem, "", name)

    if not segments and not routes and not waypoints:
        raise ValueError("KML file contains no trail lines or waypoints.")

    final_name = name or Path(fallback_name).stem
    return (
        _build_gpx(final_name, "FindTrails (KML Import)", segments, routes, waypoints),
        f"{final_name}.gpx",
    )


def _kmz_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    with zipfile.ZipFile(io.BytesIO(data)) as zf:
        kml_names = [n for n in zf.namelist() if n.lower().endswith(".kml")]
        if not kml_names:
            raise ValueError("KMZ archive contains no .kml file.")
        # Prefer the conventional doc.kml, else the largest KML member.
        kml_names.sort(
            key=lambda n: (Path(n).name.lower() != "doc.kml", -zf.getinfo(n).file_size)
        )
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
    segments: list[list[_Point]] = []
    routes: list[tuple[str, list[_Point]]] = []
    waypoints: list[tuple[float, float, float | None, str]] = []

    def _times(props: dict | None) -> list[datetime | None]:
        if not props:
            return []
        raw = None
        coord_props = props.get("coordinateProperties")
        if isinstance(coord_props, dict):
            raw = coord_props.get("times")
        if raw is None:
            raw = props.get("times")
        if isinstance(raw, list):
            return [_parse_time(str(t)) if t is not None else None for t in raw]
        return []

    def _line_pts(coords: list, times: list[datetime | None]) -> list[_Point]:
        pts: list[_Point] = []
        for i, c in enumerate(coords):
            if len(c) < 2:
                continue
            lat, lon = float(c[1]), float(c[0])
            validate_coordinate(lat, lon, "GeoJSON coordinate")
            ele = float(c[2]) if len(c) >= 3 and c[2] is not None else None
            when = times[i] if i < len(times) else None
            pts.append((lat, lon, ele, when, None))
        return pts

    def _consume_geom(geom: dict, props: dict | None = None) -> None:
        nonlocal name
        if not isinstance(geom, dict):
            return
        if props and not name:
            for k in ("name", "title", "Name", "TRLNAME", "trail_name"):
                if props.get(k):
                    name = str(props[k]).strip()
                    break
        kind = str((props or {}).get("kind") or "").strip().lower()
        feat_name = str((props or {}).get("name") or name or "")
        times = _times(props)
        gtype = geom.get("type")
        coords = geom.get("coordinates")
        if gtype == "LineString" and isinstance(coords, list):
            pts = _line_pts(coords, times)
            if len(pts) >= 2:
                if kind == "route":
                    routes.append((feat_name, pts))
                else:
                    segments.append(pts)
        elif gtype == "MultiLineString" and isinstance(coords, list):
            offset = 0
            for line in coords:
                pts = _line_pts(line, times[offset:offset + len(line)])
                offset += len(line)
                if len(pts) >= 2:
                    if kind == "route":
                        routes.append((feat_name, pts))
                    else:
                        segments.append(pts)
        elif gtype == "Point" and isinstance(coords, list) and len(coords) >= 2:
            wname = str((props or {}).get("name") or "Waypoint")
            lat, lon = float(coords[1]), float(coords[0])
            validate_coordinate(lat, lon, "GeoJSON waypoint")
            ele = float(coords[2]) if len(coords) >= 3 and coords[2] is not None else None
            waypoints.append((lat, lon, ele, wname))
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

    if not segments and not routes and not waypoints:
        raise ValueError("GeoJSON contains no LineString or Point coordinates.")

    final_name = name or Path(fallback_name).stem
    return (
        _build_gpx(final_name, "FindTrails (GeoJSON Import)", segments, routes, waypoints),
        f"{final_name}.gpx",
    )


def _tcx_bytes_to_gpx(data: bytes, fallback_name: str) -> tuple[bytes, str]:
    from app.security import reject_xml_entities

    reject_xml_entities(data)
    root = ET.fromstring(data)
    name = ""
    pts: list[_Point] = []

    for elem in root.iter():
        tag = _tag(elem)
        if tag == "Name" and not name and elem.text and elem.text.strip():
            name = elem.text.strip()
        elif tag == "Trackpoint":
            lat = lon = ele = hr = None
            when = None
            for sub in elem.iter():
                stag = _tag(sub)
                if stag == "LatitudeDegrees" and sub.text:
                    lat = float(sub.text)
                elif stag == "LongitudeDegrees" and sub.text:
                    lon = float(sub.text)
                elif stag == "AltitudeMeters" and sub.text:
                    ele = float(sub.text)
                elif stag == "Time" and sub.text and when is None:
                    when = _parse_time(sub.text)
                elif stag == "HeartRateBpm":
                    for v in sub:
                        if _tag(v) == "Value" and v.text:
                            hr = float(v.text)
            if lat is not None and lon is not None:
                validate_coordinate(lat, lon, "TCX trackpoint")
                pts.append((lat, lon, ele, when, hr))

    if len(pts) < 2:
        raise ValueError("TCX file contains fewer than 2 GPS points.")

    final_name = name or Path(fallback_name).stem
    return (
        _build_gpx(final_name, "FindTrails (TCX Import)", [pts], [], []),
        f"{final_name}.gpx",
    )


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


def _point_hr(pt: Any) -> float | None:
    for ext in getattr(pt, "extensions", []) or []:
        for el in ext.iter() if hasattr(ext, "iter") else [ext]:
            if _tag(el) in ("hr", "HeartRate") and el.text:
                try:
                    return float(el.text)
                except ValueError:
                    return None
    return None


def export_warnings(gpx_bytes: bytes, fmt: str) -> list[str]:
    """Data that would be lost exporting this GPX to fmt ('kml'/'geojson')."""
    warnings: list[str] = []
    if fmt not in ("kml", "geojson"):
        return warnings
    try:
        gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig", errors="replace"))
    except Exception:
        return warnings
    has_hr = any(
        _point_hr(p) is not None
        for trk in gpx.tracks for seg in trk.segments for p in seg.points
    )
    if has_hr:
        warnings.append(f"Heart-rate data is not supported in {fmt.upper()} export and will be omitted.")
    return warnings


def export_gpx_as_kml(gpx_bytes: bytes, trail_name: str) -> bytes:
    ET.register_namespace("", _KML_NS)
    ET.register_namespace("gx", _GX_NS)
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig", errors="replace"))
    kml = ET.Element(f"{{{_KML_NS}}}kml")
    doc = ET.SubElement(kml, f"{{{_KML_NS}}}Document")
    ET.SubElement(doc, f"{{{_KML_NS}}}name").text = trail_name

    style = ET.SubElement(doc, f"{{{_KML_NS}}}Style", id="trailLine")
    ls = ET.SubElement(style, f"{{{_KML_NS}}}LineStyle")
    ET.SubElement(ls, f"{{{_KML_NS}}}color").text = "ff2b6bff"
    ET.SubElement(ls, f"{{{_KML_NS}}}width").text = "4"

    def add_line_placemark(pm_name: str, points: list, kind: str = "") -> None:
        if len(points) < 2:
            return
        pm = ET.SubElement(doc, f"{{{_KML_NS}}}Placemark")
        ET.SubElement(pm, f"{{{_KML_NS}}}name").text = pm_name
        if kind:
            ext_data = ET.SubElement(pm, f"{{{_KML_NS}}}ExtendedData")
            data_el = ET.SubElement(ext_data, f"{{{_KML_NS}}}Data", name="kind")
            ET.SubElement(data_el, f"{{{_KML_NS}}}value").text = kind
        ET.SubElement(pm, f"{{{_KML_NS}}}styleUrl").text = "#trailLine"
        if any(p.time is not None for p in points):
            # gx:Track carries per-point timestamps; LineString cannot.
            track = ET.SubElement(pm, f"{{{_GX_NS}}}Track")
            for p in points:
                ET.SubElement(track, f"{{{_KML_NS}}}when").text = (
                    _fmt_time(p.time) if p.time is not None else ""
                )
                ET.SubElement(track, f"{{{_GX_NS}}}coord").text = (
                    f"{p.longitude:.6f} {p.latitude:.6f} "
                    f"{p.elevation if p.elevation is not None else 0:.1f}"
                )
        else:
            line = ET.SubElement(pm, f"{{{_KML_NS}}}LineString")
            ET.SubElement(line, f"{{{_KML_NS}}}tessellate").text = "1"
            ET.SubElement(line, f"{{{_KML_NS}}}coordinates").text = " ".join(
                f"{p.longitude:.6f},{p.latitude:.6f},{p.elevation if p.elevation is not None else 0:.1f}"
                for p in points
            )

    for trk in gpx.tracks:
        for idx, seg in enumerate(trk.segments):
            add_line_placemark(
                trail_name if idx == 0 else f"{trail_name} (Seg {idx + 1})", seg.points
            )
    for rte in gpx.routes:
        add_line_placemark(rte.name or f"{trail_name} (Route)", rte.points, kind="route")

    for wp in gpx.waypoints:
        pm = ET.SubElement(doc, f"{{{_KML_NS}}}Placemark")
        ET.SubElement(pm, f"{{{_KML_NS}}}name").text = wp.name or "Waypoint"
        pt = ET.SubElement(pm, f"{{{_KML_NS}}}Point")
        ET.SubElement(pt, f"{{{_KML_NS}}}coordinates").text = (
            f"{wp.longitude:.6f},{wp.latitude:.6f},{wp.elevation if wp.elevation is not None else 0:.1f}"
        )

    return b'<?xml version="1.0" encoding="UTF-8"?>\n' + ET.tostring(kml, encoding="utf-8")


def export_gpx_as_geojson(gpx_bytes: bytes, trail_name: str) -> bytes:
    gpx = gpxpy.parse(gpx_bytes.decode("utf-8-sig", errors="replace"))
    features = []

    def line_feature(feat_name: str, points: list, kind: str) -> dict | None:
        if len(points) < 2:
            return None
        coords = [
            [round(p.longitude, 6), round(p.latitude, 6)]
            + ([round(p.elevation, 1)] if p.elevation is not None else [])
            for p in points
        ]
        props: dict[str, Any] = {"name": feat_name, "kind": kind}
        if any(p.time is not None for p in points):
            props["coordinateProperties"] = {
                "times": [_fmt_time(p.time) if p.time is not None else None for p in points]
            }
        return {
            "type": "Feature",
            "properties": props,
            "geometry": {"type": "LineString", "coordinates": coords},
        }

    for trk in gpx.tracks:
        for seg in trk.segments:
            feat = line_feature(trail_name, seg.points, "track")
            if feat:
                features.append(feat)
    for rte in gpx.routes:
        feat = line_feature(rte.name or f"{trail_name} (Route)", rte.points, "route")
        if feat:
            features.append(feat)
    for wp in gpx.waypoints:
        coords = [round(wp.longitude, 6), round(wp.latitude, 6)]
        if wp.elevation is not None:
            coords.append(round(wp.elevation, 1))
        features.append(
            {
                "type": "Feature",
                "properties": {"name": wp.name or "Waypoint", "kind": "waypoint"},
                "geometry": {"type": "Point", "coordinates": coords},
            }
        )
    return json.dumps({"type": "FeatureCollection", "features": features}, indent=2).encode("utf-8")
