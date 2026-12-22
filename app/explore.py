from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from app.database import (
    get_all_existing_source_keys,
    query_discovered_in_bbox,
    upsert_discovered_trails,
)
from app.geocoder import reverse_geocode_offline
from app.gpx_utils import _downsample_coords, chain_segments, haversine_m
from app.http_client import get_async_client
from app.sources import SOURCES
from app.sources.base import USER_AGENT
from app.sources.federal_trails import (
    _BLM_QUERY_URL,
    _NPS_QUERY_URL,
    _USFS_QUERY_URL,
    _USGS_QUERY_URL,
    _friendly_trail_class,
)
from app.sources.osm_park import _SAC_LABELS, _TRAIL_HIGHWAYS

MAX_BBOX_SPAN_DEG = 0.24  # ~25 km max scan window per click


def _build_cache_record(
    source: str,
    source_id: str,
    source_label: str,
    name: str,
    segments: list[list[tuple[float, float]]],
    country: str,
    state: str,
    region: str = "",
    difficulty: str = "",
    surface: str = "",
    activities: list[str] | None = None,
    description: str = "",
    url: str = "",
) -> dict[str, Any] | None:
    chained = chain_segments(segments)
    if not chained:
        return None

    all_pts = [pt for seg in chained for pt in seg]
    if len(all_pts) < 2:
        return None

    dist_m = 0.0
    for seg in chained:
        for i in range(1, len(seg)):
            dist_m += haversine_m(seg[i - 1][0], seg[i - 1][1], seg[i][0], seg[i][1])
    dist_km = dist_m / 1000.0
    if dist_km < 0.08:
        return None

    lats = [p[0] for p in all_pts]
    lons = [p[1] for p in all_pts]
    start_lat, start_lon = all_pts[0][0], all_pts[0][1]
    end_lat, end_lon = all_pts[-1][0], all_pts[-1][1]

    is_loop = (
        "loop" in name.lower()
        or (dist_km > 0.3 and haversine_m(start_lat, start_lon, end_lat, end_lon) <= 180.0)
    )
    route_type = "Loop" if is_loop else "Trail"

    lines = [
        _downsample_coords([[round(p[1], 6), round(p[0], 6)] for p in seg], max_points=260)
        for seg in chained
    ]
    geom = (
        {"type": "LineString", "coordinates": lines[0]}
        if len(lines) == 1
        else {"type": "MultiLineString", "coordinates": lines}
    )

    return {
        "cache_key": f"{source}::{source_id}",
        "source": source,
        "source_id": source_id,
        "source_label": source_label,
        "name": name,
        "country": country,
        "state": state,
        "region": region,
        "distance_km": round(dist_km, 2),
        "route_type": route_type,
        "difficulty": difficulty,
        "surface": surface,
        "activities": json.dumps(activities or ["Hiking"]),
        "description": description,
        "url": url,
        "min_lat": min(lats),
        "max_lat": max(lats),
        "min_lon": min(lons),
        "max_lon": max(lons),
        "start_lat": round(start_lat, 5),
        "start_lon": round(start_lon, 5),
        "geojson": json.dumps(geom, separators=(",", ":")),
    }


async def _scan_osm_bbox(
    client: httpx.AsyncClient,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    # OSM v0.6 map API limit is 0.25 sq deg; clamp slightly if needed
    lat_span = north - south
    lon_span = east - west
    if lat_span * lon_span > 0.22:
        mid_lat = (south + north) / 2.0
        mid_lon = (west + east) / 2.0
        half = 0.21
        south, north = mid_lat - half, mid_lat + half
        west, east = mid_lon - half, mid_lon + half

    resp = await client.get(
        "https://api.openstreetmap.org/api/0.6/map.json",
        params={"bbox": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}"},
    )
    resp.raise_for_status()
    elements = resp.json().get("elements") or []

    nodes = {
        int(el["id"]): (float(el["lat"]), float(el["lon"]))
        for el in elements
        if el.get("type") == "node" and "lat" in el and "lon" in el
    }

    grouped: dict[str, dict[str, Any]] = {}
    for el in elements:
        if el.get("type") != "way":
            continue
        tags = el.get("tags") or {}
        hw = tags.get("highway")
        if hw not in _TRAIL_HIGHWAYS:
            continue
        if tags.get("access") in ("no", "private"):
            continue
        name = (tags.get("name") or "").strip()
        if not name:
            continue
        pts = [nodes[nid] for nid in (el.get("nodes") or []) if nid in nodes]
        if len(pts) < 2:
            continue

        key = name.lower()
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "name": name,
                "segments": [],
                "way_ids": [],
                "surface": "",
                "sac_scale": "",
                "foot": "",
                "bicycle": "",
                "horse": "",
                "dog": "",
                "informal": False,
                "highway": hw,
            }
            grouped[key] = entry
        entry["segments"].append(pts)
        entry["way_ids"].append(str(el.get("id", "")))
        if not entry["surface"] and tags.get("surface"):
            entry["surface"] = tags["surface"]
        if not entry["sac_scale"] and tags.get("sac_scale"):
            entry["sac_scale"] = tags["sac_scale"]
        if tags.get("informal") == "yes":
            entry["informal"] = True
        for k in ("foot", "bicycle", "horse", "dog"):
            if not entry[k] and tags.get(k):
                entry[k] = tags[k]

    osm_adapter = SOURCES["osm_park"]
    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        first_way = entry["way_ids"][0]
        sid = f"osm_{first_way}"
        osm_adapter._cache[sid] = {"name": entry["name"], "segments": entry["segments"]}

        acts = []
        if entry["foot"] != "no":
            acts.append("Hiking")
        if entry["bicycle"] in ("yes", "designated") or "bike" in entry["name"].lower() or "mtb" in entry["name"].lower():
            acts.append("Bike")
        if entry["horse"] in ("yes", "designated") or entry["highway"] == "bridleway":
            acts.append("Horse")
        if entry["dog"] in ("yes", "leashed"):
            acts.append("Dogs OK")

        rec = _build_cache_record(
            source="osm_park",
            source_id=sid,
            source_label="OpenStreetMap",
            name=entry["name"],
            segments=entry["segments"],
            country=country,
            state=state,
            region="OpenStreetMap",
            difficulty=_SAC_LABELS.get(entry["sac_scale"], ""),
            surface=entry["surface"].replace("_", " ").title() if entry["surface"] else "",
            activities=acts or ["Hiking"],
            url=f"https://www.openstreetmap.org/way/{first_way}",
        )
        if rec:
            records.append(rec)
    return records


async def _scan_arcgis_bbox(
    client: httpx.AsyncClient,
    url: str,
    source: str,
    source_label: str,
    prefix: str,
    out_fields: str,
    where: str,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    params = {
        "where": where,
        "geometry": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": out_fields,
        "returnGeometry": "true",
        "outSR": "4326",
        "resultRecordCount": "350",
        "f": "json",
    }
    resp = await client.get(url, params=params)
    resp.raise_for_status()
    features = resp.json().get("features") or []
    if not features:
        return []

    grouped: dict[str, dict[str, Any]] = {}
    for feat in features:
        attrs = feat.get("attributes") or {}
        paths = (feat.get("geometry") or {}).get("paths") or []
        if not paths:
            continue

        if source == "usfs_trails":
            name = str(attrs.get("trail_name") or "").strip()
            tno = str(attrs.get("trail_no") or "").strip()
            oid = str(attrs.get("objectid") or "")
            diff = _friendly_trail_class(attrs.get("trail_class"))
            surf = str(attrs.get("trail_surface") or "").strip().title()
            use_raw = str(attrs.get("allowed_terra_use") or "").strip()
            usfs_map = {"1": "Hiking", "2": "Horse", "3": "Bike", "4": "Motorcycle", "5": "ATV"}
            acts = [usfs_map[ch] for ch in use_raw if ch in usfs_map] if use_raw.isdigit() else ["Hiking"]
            display = f"{name} (#{tno})" if tno and tno not in name else name
        elif source == "nps_trails":
            name = str(attrs.get("TRLNAME") or attrs.get("TRLALTNAME") or "").strip()
            oid = str(attrs.get("OBJECTID") or "")
            diff = _friendly_trail_class(attrs.get("TRLCLASS"))
            surf = str(attrs.get("TRLSURFACE") or "").strip()
            use_raw = str(attrs.get("TRLUSE") or "")
            acts = [a.strip() for a in re.split(r"[,;/|]+", use_raw) if a.strip()] or ["Hiking"]
            display = name
        elif source == "usgs_trails":
            name = str(attrs.get("name") or attrs.get("namealternate") or "").strip()
            tno = str(attrs.get("trailnumber") or "").strip()
            oid = str(attrs.get("objectid") or "")
            diff = ""
            surf = str(attrs.get("trailsurface") or "").strip().title()
            acts = ["Hiking"]
            if str(attrs.get("pets") or "").lower() in ("yes", "y", "leashed"):
                acts.append("Dogs OK")
            if str(attrs.get("ebike") or "").lower() in ("yes", "y"):
                acts.append("Bike")
            if str(attrs.get("livestock") or "").lower() in ("yes", "y"):
                acts.append("Horse")
            display = f"{name} (#{tno})" if tno and tno not in name else name
        else:  # blm_trails
            name = str(attrs.get("ROUTE_PRMRY_NM") or "").strip()
            if name.lower() in ("unknown", "unnamed", "none"):
                continue
            oid = str(attrs.get("OBJECTID") or "")
            diff = ""
            surf = str(attrs.get("OBSRVE_SRFCE_TYPE") or "").strip().title()
            if surf.lower() == "unknown":
                surf = ""
            mode = str(attrs.get("PLAN_MODE_TRNSPRT") or "").strip()
            acts = [a.strip() for a in re.split(r"[,;/|]+", mode) if a.strip() and a.strip().lower() != "unknown"] or ["Hiking"]
            display = name

        if not name:
            continue

        segs = [
            [(float(pt[1]), float(pt[0])) for pt in path if len(pt) >= 2]
            for path in paths
        ]
        segs = [s for s in segs if len(s) >= 2]
        if not segs:
            continue

        key = display.lower()
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "name": display,
                "oid": oid,
                "paths": [],
                "segments": [],
                "diff": diff,
                "surf": surf,
                "acts": acts,
            }
            grouped[key] = entry
        entry["paths"].extend(paths)
        entry["segments"].extend(segs)

    adapter = SOURCES[source]
    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        sid = f"{prefix}_{entry['oid']}"
        adapter._cache[sid] = {"name": entry["name"], "paths": entry["paths"]}
        rec = _build_cache_record(
            source=source,
            source_id=sid,
            source_label=source_label,
            name=entry["name"],
            segments=entry["segments"],
            country=country,
            state=state,
            region=source_label,
            difficulty=entry["diff"],
            surface=entry["surf"],
            activities=entry["acts"],
            url=adapter.website,
        )
        if rec:
            records.append(rec)
    return records


def _rows_to_geojson(rows: list[dict[str, Any]], saved_keys: set[str]) -> dict[str, Any]:
    features = []
    for r in rows:
        key = r["cache_key"]
        features.append(
            {
                "type": "Feature",
                "id": key,
                "geometry": r["geojson"],
                "properties": {
                    "cache_key": key,
                    "source": r["source"],
                    "source_id": r["source_id"],
                    "source_label": r["source_label"],
                    "name": r["name"],
                    "country": r["country"],
                    "state": r["state"],
                    "region": r["region"],
                    "distance_km": r["distance_km"],
                    "route_type": r["route_type"],
                    "difficulty": r["difficulty"],
                    "surface": r["surface"],
                    "activities": r["activities"],
                    "start_lat": r["start_lat"],
                    "start_lon": r["start_lon"],
                    "url": r["url"],
                    "already_downloaded": key in saved_keys,
                },
            }
        )
    return {"type": "FeatureCollection", "features": features}


def get_cached_explore_bbox(south: float, north: float, west: float, east: float) -> dict[str, Any]:
    rows = query_discovered_in_bbox(south, north, west, east, limit=600)
    saved_keys = get_all_existing_source_keys()
    return {
        "count": len(rows),
        "from_cache": True,
        "geojson": _rows_to_geojson(rows, saved_keys),
    }


async def explore_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    refresh: bool = False,
) -> dict[str, Any]:
    lat_span = abs(north - south)
    lon_span = abs(east - west)
    if lat_span > MAX_BBOX_SPAN_DEG or lon_span > MAX_BBOX_SPAN_DEG:
        raise ValueError(
            "Selected area is too large. Zoom in closer (to roughly a 15–20 km window) before exploring."
        )

    # Check local SQLite discovery cache first unless user explicitly requested Refresh
    if not refresh:
        cached = query_discovered_in_bbox(south, north, west, east, limit=600)
        if cached:
            saved_keys = get_all_existing_source_keys()
            return {
                "count": len(cached),
                "from_cache": True,
                "newly_cached": 0,
                "source_counts": {},
                "geojson": _rows_to_geojson(cached, saved_keys),
            }

    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    country, state = reverse_geocode_offline(mid_lat, mid_lon)

    client = get_async_client()
    tasks = [
        ("OpenStreetMap", _scan_osm_bbox(client, south, north, west, east, country, state)),
        (
            "USFS",
            _scan_arcgis_bbox(
                client,
                _USFS_QUERY_URL,
                "usfs_trails",
                "U.S. Forest Service",
                "usfs",
                "objectid,trail_name,trail_no,trail_class,trail_surface,allowed_terra_use",
                "trail_name IS NOT NULL AND trail_name <> ''",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
        (
            "NPS",
            _scan_arcgis_bbox(
                client,
                _NPS_QUERY_URL,
                "nps_trails",
                "National Park Service",
                "nps",
                "OBJECTID,TRLNAME,TRLALTNAME,TRLCLASS,TRLSURFACE,TRLUSE",
                "TRLNAME IS NOT NULL AND TRLNAME <> ''",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
        (
            "USGS",
            _scan_arcgis_bbox(
                client,
                _USGS_QUERY_URL,
                "usgs_trails",
                "USGS Trails",
                "usgs",
                "objectid,name,namealternate,trailnumber,trailsurface,pets,ebike,livestock",
                "name IS NOT NULL AND name <> ''",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
        (
            "BLM",
            _scan_arcgis_bbox(
                client,
                _BLM_QUERY_URL,
                "blm_trails",
                "BLM Public Lands",
                "blm",
                "OBJECTID,ROUTE_PRMRY_NM,OBSRVE_SRFCE_TYPE,PLAN_MODE_TRNSPRT",
                "ROUTE_PRMRY_NM IS NOT NULL AND ROUTE_PRMRY_NM <> ''",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
    ]
    results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)

    all_records: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    for (label, _), res in zip(tasks, results):
        if isinstance(res, Exception):
            source_counts[label] = 0
            continue
        source_counts[label] = len(res)
        all_records.extend(res)

    newly_cached = upsert_discovered_trails(all_records)
    rows = query_discovered_in_bbox(south, north, west, east, limit=600)
    saved_keys = get_all_existing_source_keys()

    return {
        "count": len(rows),
        "from_cache": False,
        "newly_cached": newly_cached,
        "source_counts": source_counts,
        "geojson": _rows_to_geojson(rows, saved_keys),
    }
