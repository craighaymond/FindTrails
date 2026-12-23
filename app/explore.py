from __future__ import annotations

import asyncio
import json
import re
from typing import Any

import httpx

from app.database import (
    get_all_existing_source_keys,
    list_trails,
    query_discovered_in_bbox,
    upsert_discovered_trails,
)
from app.geocoder import reverse_geocode_offline
from app.gpx_utils import _downsample_coords, chain_segments, haversine_m
from app.http_client import fetch_osm_bbox_elements, get_async_client
from app.sources import SOURCES
from app.threading_pool import get_worker_pool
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


def _parse_osm_trail_elements(
    elements: list[dict[str, Any]], country: str, state: str
) -> list[dict[str, Any]]:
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
        piste = tags.get("piste:type")
        if hw not in _TRAIL_HIGHWAYS and not piste:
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
                "mtb_scale": "",
                "horse": "",
                "dog": "",
                "motor_vehicle": "",
                "atv": "",
                "four_wd": "",
                "piste_type": "",
                "snowmobile": "",
                "informal": False,
                "highway": hw or "",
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
        for k, tk in (
            ("foot", "foot"),
            ("bicycle", "bicycle"),
            ("mtb_scale", "mtb:scale"),
            ("horse", "horse"),
            ("dog", "dog"),
            ("motor_vehicle", "motor_vehicle"),
            ("atv", "atv"),
            ("four_wd", "4wd_only"),
            ("piste_type", "piste:type"),
            ("snowmobile", "snowmobile"),
        ):
            if not entry[k] and tags.get(tk):
                entry[k] = tags[tk]

    osm_adapter = SOURCES["osm_park"]
    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        first_way = entry["way_ids"][0]
        sid = f"osm_{first_way}"
        osm_adapter._cache[sid] = {"name": entry["name"], "segments": entry["segments"]}

        nl = entry["name"].lower()
        acts = []
        if entry["foot"] != "no" and not entry["piste_type"]:
            acts.append("Hiking")
        if (
            entry["bicycle"] in ("yes", "designated")
            or bool(entry["mtb_scale"])
            or entry["highway"] == "cycleway"
            or "bike" in nl
            or "mtb" in nl
        ):
            acts.append("Bike")
        if entry["horse"] in ("yes", "designated") or entry["highway"] == "bridleway":
            acts.append("Horse")
        if (
            entry["motor_vehicle"] in ("yes", "designated")
            or entry["atv"] in ("yes", "designated")
            or entry["four_wd"] in ("yes", "recommended")
            or any(w in nl for w in ("jeep", "4wd", "4x4", "ohv", "atv"))
        ):
            acts.append("4WD / OHV")
        if (
            bool(entry["piste_type"])
            or entry["snowmobile"] in ("yes", "designated")
            or any(w in nl for w in ("ski", "snowshoe", "nordic"))
        ):
            acts.append("Ski / Snow")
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


async def _fetch_osm_elements_adaptive(
    south: float,
    north: float,
    west: float,
    east: float,
    sem: asyncio.Semaphore,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """
    Fetch OSM elements for a bbox; if OSM rejects a dense city-adjacent box
    (HTTP 400 / 50,000-node limit), gently subdivide into 2x2 quadrants.
    """
    try:
        async with sem:
            elements = await fetch_osm_bbox_elements(south, north, west, east)
    except Exception:
        elements = []
    if elements or depth >= 2:
        return elements
    lat_span = north - south
    lon_span = east - west
    if lat_span < 0.02 and lon_span < 0.02:
        return []
    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    quads = [
        (south, mid_lat, west, mid_lon),
        (south, mid_lat, mid_lon, east),
        (mid_lat, north, west, mid_lon),
        (mid_lat, north, mid_lon, east),
    ]
    sub_results = await asyncio.gather(
        *(_fetch_osm_elements_adaptive(s, n, w, e, sem, depth + 1) for s, n, w, e in quads),
        return_exceptions=True,
    )
    merged: dict[tuple[str, Any], dict[str, Any]] = {}
    for res in sub_results:
        if isinstance(res, list):
            for el in res:
                merged[(str(el.get("type", "")), el.get("id"))] = el
    return list(merged.values())


async def _scan_osm_bbox(
    client: httpx.AsyncClient,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    sem = asyncio.Semaphore(2)
    elements = await _fetch_osm_elements_adaptive(south, north, west, east, sem)
    if not elements:
        return []
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_worker_pool(), _parse_osm_trail_elements, elements, country, state
    )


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
            usfs_map = {
                "1": "Hiking",
                "2": "Horse",
                "3": "Bike",
                "4": "4WD / OHV",
                "5": "4WD / OHV",
                "6": "4WD / OHV",
                "7": "Ski / Snow",
            }
            acts = list(dict.fromkeys(usfs_map[ch] for ch in use_raw if ch in usfs_map)) if use_raw.isdigit() else ["Hiking"]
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


def _rows_to_geojson(
    rows: list[dict[str, Any]],
    saved_keys: set[str],
    bbox: tuple[float, float, float, float] | None = None,
) -> dict[str, Any]:
    features = []
    seen_keys: set[str] = set()
    for r in rows:
        key = r["cache_key"]
        seen_keys.add(key)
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

    # Always include the user's own saved library trails in this bbox so trails from
    # RideWithGPS, Garmin, AllTrails, etc. appear in orange ("In Library") on Explore!
    if bbox is not None:
        south, north, west, east = bbox
        for t in list_trails(include_geojson=True):
            if (
                t.get("max_lat") is None
                or t["max_lat"] < south
                or t["min_lat"] > north
                or t["max_lon"] < west
                or t["min_lon"] > east
            ):
                continue
            src_key = f"{t.get('source') or ''}:{t.get('source_id') or ''}"
            if src_key in seen_keys:
                continue
            gj = t.get("geojson")
            if isinstance(gj, str):
                try:
                    gj = json.loads(gj)
                except Exception:
                    continue
            if not isinstance(gj, dict):
                continue
            lib_key = f"library:{t['id']}"
            features.append(
                {
                    "type": "Feature",
                    "id": lib_key,
                    "geometry": gj,
                    "properties": {
                        "cache_key": lib_key,
                        "source": t.get("source") or "library",
                        "source_id": str(t.get("source_id") or t["id"]),
                        "source_label": "My Library",
                        "name": t["name"],
                        "country": t.get("country") or "",
                        "state": t.get("state") or "",
                        "region": "My Library",
                        "distance_km": float(t.get("distance_km") or 0.0),
                        "route_type": t.get("route_type") or "One-Way",
                        "difficulty": "",
                        "surface": "",
                        "activities": ["Hiking"],
                        "start_lat": t.get("start_lat"),
                        "start_lon": t.get("start_lon"),
                        "url": "",
                        "already_downloaded": True,
                        "library_id": t["id"],
                    },
                }
            )

    return {"type": "FeatureCollection", "features": features}


def get_cached_explore_bbox(south: float, north: float, west: float, east: float) -> dict[str, Any]:
    rows = query_discovered_in_bbox(south, north, west, east, limit=600)
    saved_keys = get_all_existing_source_keys()
    gj = _rows_to_geojson(rows, saved_keys, bbox=(south, north, west, east))
    return {
        "count": len(gj["features"]),
        "from_cache": True,
        "geojson": gj,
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
            gj = _rows_to_geojson(cached, saved_keys, bbox=(south, north, west, east))
            return {
                "count": len(gj["features"]),
                "from_cache": True,
                "newly_cached": 0,
                "source_counts": {},
                "geojson": gj,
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
    gj = _rows_to_geojson(rows, saved_keys, bbox=(south, north, west, east))

    return {
        "count": len(gj["features"]),
        "from_cache": False,
        "newly_cached": newly_cached,
        "source_counts": source_counts,
        "geojson": gj,
    }
