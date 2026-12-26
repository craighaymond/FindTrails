from __future__ import annotations

import asyncio
import json
import math
import re
import time
from typing import Any

import httpx

from app.bounded_cache import BoundedTTLCache
from app.database import (
    count_discovered_in_bbox,
    count_trails_in_bbox,
    explore_data_fingerprint,
    get_existing_source_keys_for,
    get_fresh_scanned_tiles,
    list_trails_in_bbox,
    mark_tile_scanned,
    query_discovered_in_bbox,
    upsert_discovered_trails,
)
from app.geometry import simplify_geojson, tolerance_for_zoom
from app.geocoder import reverse_geocode_offline
from app.gpx_utils import _downsample_coords, chain_segments, haversine_m
from app.http_client import (
    fetch_osm_bbox_elements,
    fetch_overpass_trail_elements,
    get_async_client,
)
from app.regions import detect_region_from_coords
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
from app.sources.regional_trails import (
    _BC_WFS_URL,
    _NORWAY_WFS_URL,
    _NZ_DOC_QUERY_URL,
    _PARKS_CANADA_QUERY_URL,
    _QLD_PARKS_QUERY_URL,
    _SWISSTOPO_IDENTIFY_URL,
    _UK_NATIONAL_TRAILS_QUERY_URL,
)
from app.sources.waymarked import _extract_linestrings

MAX_BBOX_SPAN_DEG = 0.24  # ~25 km max scan window per chunk
TILE_SIZE_DEG = 0.08  # Fixed world-grid tile size (~8-9 km) for cache-friendly panning
TILE_CACHE_TTL_DAYS = 30
MAX_PLAN_TILES = 25
# Explore cached-bundle caps. Nearest-to-center trails win; totals are
# always disclosed to the UI ("showing N of M — zoom in") instead of the
# old silent alphabetical LIMIT 600 truncation.
EXPLORE_DISCOVERED_CAP = 300
EXPLORE_LIBRARY_CAP = 300
# Repeat-pan response cache for the cached bundle, keyed by bbox + zoom
# bucket + data fingerprint (any ingest/delete/upsert/clear changes the
# fingerprint), bounded and short-TTL as a backstop.
_EXPLORE_BUNDLE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=32, ttl_seconds=120.0)
# Pre-serialized bundle JSON, keyed by (bundle cache key, response_cache
# flag): a repeat pan returns bytes instead of re-serializing a
# multi-MB dict on the event loop (FastAPI would do it there). Same
# fingerprint invalidation as the dict cache above.
_EXPLORE_BUNDLE_BYTES_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=64, ttl_seconds=120.0)


def _zoom_bucket(zoom: float | None) -> int:
    if zoom is None:
        return 11
    return max(0, min(16, int(round(float(zoom)))))


def _bbox_center(
    south: float, north: float, west: float, east: float
) -> tuple[float, float]:
    mid_lon = (west + east) / 2.0
    if west > east:  # antimeridian-wrapping viewport
        mid_lon = ((west + east + 360.0) / 2.0 + 540.0) % 360.0 - 180.0
    return ((south + north) / 2.0, mid_lon)

# Per-host concurrency caps so parallel chunk workers keep distinct servers busy
# without flooding any single upstream API.
_HOST_LIMITS: dict[str, int] = {
    "osm": 2,
    "usfs": 2,
    "nps": 2,
    "usgs": 2,
    "blm": 2,
    "pc": 2,
    "nzdoc": 2,
    "bc": 2,
    "ch": 2,
    "no": 2,
    "uknt": 2,
    "qld": 2,
    "wm_hiking": 2,
    "wm_mtb": 2,
}
_HOST_SEMAPHORES: dict[tuple[int, str], asyncio.Semaphore] = {}
_HOST_COOLDOWN_UNTIL: dict[str, tuple[float, int]] = {}  # host_key -> (monotonic_until, status_code)


class _SourceThrottledError(Exception):
    def __init__(self, host_key: str, status_code: int) -> None:
        super().__init__(f"{host_key} HTTP {status_code}")
        self.host_key = host_key
        self.status_code = status_code


def _check_host_cooldown(host_key: str) -> None:
    entry = _HOST_COOLDOWN_UNTIL.get(host_key)
    if entry and time.monotonic() < entry[0]:
        raise _SourceThrottledError(host_key, entry[1])


def _record_host_throttle(host_key: str, status_code: int, retry_after_hdr: str | None = None) -> None:
    if retry_after_hdr and retry_after_hdr.isdigit():
        wait_s = min(max(float(retry_after_hdr), 10.0), 120.0)
    elif status_code == 403:
        wait_s = 60.0
    else:
        wait_s = 25.0
    _HOST_COOLDOWN_UNTIL[host_key] = (time.monotonic() + wait_s, status_code)


def _get_host_semaphore(host_key: str) -> asyncio.Semaphore:
    loop_id = id(asyncio.get_running_loop())
    key = (loop_id, host_key)
    sem = _HOST_SEMAPHORES.get(key)
    if sem is None:
        sem = asyncio.Semaphore(_HOST_LIMITS.get(host_key, 2))
        _HOST_SEMAPHORES[key] = sem
    return sem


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
    from app.gpx_utils import _longitude_bounds

    min_lon, max_lon, _center_lon = _longitude_bounds(lons)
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
        "min_lon": min_lon,
        "max_lon": max_lon,
        "start_lat": round(start_lat, 5),
        "start_lon": round(start_lon, 5),
        "geojson": json.dumps(geom, separators=(",", ":")),
    }


_PISTE_DIFF_LABELS: dict[str, str] = {
    "novice": "Green (Easy)",
    "easy": "Green (Easy)",
    "intermediate": "Blue (Intermediate)",
    "advanced": "Black Diamond",
    "expert": "Double Black",
    "freeride": "Double Black",
    "extreme": "Double Black",
}

_MTB_SCALE_LABELS: dict[str, str] = {
    "0": "Green (MTB S0)",
    "1": "Blue (MTB S1)",
    "2": "Blue-Black (MTB S2)",
    "3": "Black (MTB S3)",
    "4": "Double Black (MTB S4+)",
    "5": "Double Black (MTB S4+)",
    "6": "Double Black (MTB S4+)",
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
                "piste_difficulty": "",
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
            ("piste_difficulty", "piste:difficulty"),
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

        mtb_key = entry["mtb_scale"].strip().rstrip("+-")
        diff_label = (
            _PISTE_DIFF_LABELS.get(entry["piste_difficulty"].strip().lower(), "")
            or _MTB_SCALE_LABELS.get(mtb_key, "")
            or _SAC_LABELS.get(entry["sac_scale"], "")
        )

        rec = _build_cache_record(
            source="osm_park",
            source_id=sid,
            source_label="OpenStreetMap",
            name=entry["name"],
            segments=entry["segments"],
            country=country,
            state=state,
            region="OpenStreetMap",
            difficulty=diff_label,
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
    Fallback OSM /api/0.6/map.json fetcher: ONLY subdivides on HTTP 400 (50k-node limit),
    never on 429/403/503 throttling, and caps recursion at depth=1 to avoid long stalls.
    """
    try:
        async with sem:
            return await fetch_osm_bbox_elements(south, north, west, east)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (429, 403, 503):
            _record_host_throttle("osm", code, exc.response.headers.get("Retry-After"))
            raise _SourceThrottledError("osm", code) from exc
        if code != 400 or depth >= 1:
            return []
    except Exception:
        return []

    lat_span = north - south
    lon_span = east - west
    if lat_span < 0.025 and lon_span < 0.025:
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
        if isinstance(res, _SourceThrottledError):
            raise res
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
    _check_host_cooldown("osm")
    sem = _get_host_semaphore("osm")
    elements: list[dict[str, Any]] | None = None

    # Fast path: Overpass API filters to named trails server-side (1-2s even next to big cities)
    try:
        async with sem:
            elements = await fetch_overpass_trail_elements(south, north, west, east)
    except httpx.HTTPStatusError as exc:
        code = exc.response.status_code
        if code in (429, 403, 503):
            _record_host_throttle("osm", code, exc.response.headers.get("Retry-After"))
            raise _SourceThrottledError("osm", code) from exc
        elements = None
    except Exception:
        elements = None

    if elements is None:
        elements = await _fetch_osm_elements_adaptive(south, north, west, east, sem)
    if not elements:
        return []
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_worker_pool(), _parse_osm_trail_elements, elements, country, state
    )


def _parse_arcgis_features(
    features: list[dict[str, Any]],
    source: str,
    source_label: str,
    prefix: str,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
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
        elif source == "nz_doc":
            name = str(attrs.get("TechObjectName") or "").strip()
            oid = str(attrs.get("OBJECTID") or "")
            diff = str(attrs.get("CharValue3") or attrs.get("SubObjectType") or "").strip()
            surf = ""
            acts = ["Hiking"]
            perm = str(attrs.get("CharValue5") or "").lower()
            if "bike" in perm or "mtb" in perm or "cycl" in perm:
                acts.append("Bike")
            if "horse" in perm:
                acts.append("Horse")
            dogs = str(attrs.get("CharValue6") or "").lower()
            if "yes" in dogs or "leash" in dogs or "permit" in dogs:
                acts.append("Dogs OK")
            display = name
        elif source == "parks_canada":
            name = str(attrs.get("Name_Official_e") or attrs.get("Nom_Officiel_f") or "").strip()
            oid = str(attrs.get("OBJECTID") or "")
            diff = ""
            surf = ""
            acts = ["Hiking"]
            display = name
        elif source == "au_qld_parks":
            name = str(attrs.get("name") or "").strip()
            oid = str(attrs.get("objectid") or "")
            diff = str(attrs.get("subcat") or "").strip()
            surf = str(attrs.get("material") or "").strip()
            acts = []
            if str(attrs.get("ped") or "").lower() not in ("no", "prohibited"):
                acts.append("Hiking")
            if str(attrs.get("mtb") or "").lower() in ("yes", "y", "permitted"):
                acts.append("Bike")
            if str(attrs.get("horse") or "").lower() in ("yes", "y", "permitted"):
                acts.append("Horse")
            if "4wd" in str(attrs.get("traffic") or "").lower():
                acts.append("4WD")
            acts = acts or ["Hiking"]
            display = name
        elif source == "uk_national_trails":
            name = str(attrs.get("Name") or "").strip()
            oid = str(attrs.get("OBJECTID") or "")
            diff = ""
            surf = ""
            acts = ["Hiking"]
            display = name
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


async def _fetch_arcgis_features_adaptive(
    client: httpx.AsyncClient,
    url: str,
    prefix: str,
    out_fields: str,
    where: str,
    south: float,
    north: float,
    west: float,
    east: float,
    sem: asyncio.Semaphore,
    depth: int = 0,
) -> list[dict[str, Any]]:
    """
    Query an ArcGIS FeatureServer/MapServer bbox; if the server reports
    exceededTransferLimit (dense trail hub > 350 records), auto-split 2x2.
    """
    params = {
        "where": where,
        "geometry": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": out_fields,
        "returnGeometry": "true",
        "maxAllowableOffset": "0.00005",  # ~5 m server-side simplification
        "geometryPrecision": "6",
        "outSR": "4326",
        "resultRecordCount": "350",
        "f": "json",
    }
    _check_host_cooldown(prefix)
    async with sem:
        resp = await client.get(url, params=params)
        if resp.status_code in (429, 403, 503):
            _record_host_throttle(prefix, resp.status_code, resp.headers.get("Retry-After"))
            raise _SourceThrottledError(prefix, resp.status_code)
        resp.raise_for_status()
        payload = resp.json()

    features = payload.get("features") or []
    if (
        not payload.get("exceededTransferLimit")
        or depth >= 2
        or (north - south < 0.015 and east - west < 0.015)
    ):
        return features

    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    quads = [
        (south, mid_lat, west, mid_lon),
        (south, mid_lat, mid_lon, east),
        (mid_lat, north, west, mid_lon),
        (mid_lat, north, mid_lon, east),
    ]
    sub_results = await asyncio.gather(
        *(
            _fetch_arcgis_features_adaptive(
                client, url, prefix, out_fields, where, s, n, w, e, sem, depth + 1
            )
            for s, n, w, e in quads
        ),
        return_exceptions=True,
    )
    merged: list[dict[str, Any]] = []
    seen_oids: set[str] = set()
    for res in sub_results:
        if isinstance(res, _SourceThrottledError):
            raise res
        if not isinstance(res, list):
            continue
        for feat in res:
            attrs = feat.get("attributes") or {}
            oid = attrs.get("objectid") or attrs.get("OBJECTID")
            oid_key = str(oid) if oid is not None else ""
            if oid_key:
                if oid_key in seen_oids:
                    continue
                seen_oids.add(oid_key)
            merged.append(feat)
    return merged or features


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
    _check_host_cooldown(prefix)
    sem = _get_host_semaphore(prefix)
    features = await _fetch_arcgis_features_adaptive(
        client, url, prefix, out_fields, where, south, north, west, east, sem
    )
    if not features:
        return []
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_worker_pool(),
        _parse_arcgis_features,
        features,
        source,
        source_label,
        prefix,
        country,
        state,
    )


def _rows_to_geojson(
    rows: list[dict[str, Any]],
    saved_keys: set[str],
    bbox: tuple[float, float, float, float] | None = None,
    zoom: float | None = None,
    library_cap: int = EXPLORE_LIBRARY_CAP,
) -> dict[str, Any]:
    # Decimate line geometry to ~1.5px at the current zoom (same
    # Douglas-Peucker as the library map). Full detail returns at
    # zoom >= 14 and always on trail select/preview.
    tolerance = tolerance_for_zoom(_zoom_bucket(zoom))
    features = []
    seen_keys: set[str] = set()
    for r in rows:
        key = r["cache_key"]
        seen_keys.add(key)
        features.append(
            {
                "type": "Feature",
                "id": key,
                "geometry": simplify_geojson(r["geojson"], tolerance),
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
    library_total = 0
    library_shown = 0
    library_overlap = 0
    if bbox is not None:
        south, north, west, east = bbox
        # Bbox filtering in SQL (idx_trails_bounds), capped and ordered
        # nearest-to-viewport-center, instead of unbounded full geometry
        # for every library trail in view on every pan.
        library_total = count_trails_in_bbox(south, north, west, east)
        for t in list_trails_in_bbox(
            south, north, west, east,
            include_geojson=True,
            limit=library_cap,
            order_center=_bbox_center(south, north, west, east),
        ):
            src_key = f"{t.get('source') or ''}::{t.get('source_id') or ''}"
            if src_key in seen_keys:
                library_overlap += 1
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
            library_shown += 1
            features.append(
                {
                    "type": "Feature",
                    "id": lib_key,
                    "geometry": simplify_geojson(gj, tolerance),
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

    return {
        "type": "FeatureCollection",
        "features": features,
        "_library_total": max(0, library_total - library_overlap),
        "_library_shown": library_shown,
    }


def _build_cached_bundle(
    south: float, north: float, west: float, east: float, zoom: float | None = None
) -> dict[str, Any]:
    center = _bbox_center(south, north, west, east)
    discovered_total = count_discovered_in_bbox(south, north, west, east)
    rows = query_discovered_in_bbox(
        south, north, west, east, limit=EXPLORE_DISCOVERED_CAP, center=center
    )
    # Scoped already-downloaded check: only the candidate keys, not a
    # whole-library scan per pan.
    saved_keys = get_existing_source_keys_for(r["cache_key"] for r in rows)
    gj = _rows_to_geojson(rows, saved_keys, bbox=(south, north, west, east), zoom=zoom)
    library_total = gj.pop("_library_total", 0)
    library_shown = gj.pop("_library_shown", 0)
    shown = len(gj["features"])
    total = discovered_total + library_total
    return {
        "count": shown,
        "total": total,
        "discovered_shown": len(rows),
        "discovered_total": discovered_total,
        "library_shown": library_shown,
        "library_total": library_total,
        "truncated": total > shown,
        "from_cache": True,
        "geojson": gj,
    }


def get_cached_explore_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    zoom: float | None = None,
) -> dict[str, Any]:
    return _cached_bundle(south, north, west, east, zoom=zoom)[1]


def get_cached_explore_bbox_bytes(
    south: float,
    north: float,
    west: float,
    east: float,
    zoom: float | None = None,
) -> bytes:
    """Bundle as pre-serialized JSON bytes for the HTTP endpoint.

    Serialization happens once per (bbox, zoom, fingerprint) in the
    worker thread that builds the bundle; repeat pans are a bytes
    lookup, never a multi-MB json.dumps on the event loop."""
    cache_key, bundle = _cached_bundle(south, north, west, east, zoom=zoom)
    if cache_key is None:
        return json.dumps(bundle, separators=(",", ":")).encode("utf-8")
    bytes_key = (cache_key, bool(bundle.get("response_cache")))
    cached = _EXPLORE_BUNDLE_BYTES_CACHE.get(bytes_key)
    if cached is not None:
        return cached
    body = json.dumps(bundle, separators=(",", ":")).encode("utf-8")
    _EXPLORE_BUNDLE_BYTES_CACHE[bytes_key] = body
    return body


def _cached_bundle(
    south: float,
    north: float,
    west: float,
    east: float,
    zoom: float | None = None,
) -> tuple[tuple | None, dict[str, Any]]:
    """Cached discovered + library trails for a viewport, decimated by zoom.

    Repeat pans hit a bounded response cache keyed by bbox + zoom bucket
    + data fingerprint; any ingest/delete/download/upsert/clear changes
    the fingerprint, so cached bundles never go stale.
    """
    # Snap to a 0.01-degree grid so small pans (and rotate/pitch wobble
    # in 3D) hit the response cache instead of rebuilding the bundle
    # (100-500 ms in dense areas) for every distinct bbox. Edges move
    # at most ~0.5 km; caps/nearest-center ordering and truncation
    # disclosure unchanged.
    south, north = round(south, 2), round(north, 2)
    west, east = round(west, 2), round(east, 2)
    if north <= south:
        north = south + 0.01
    # Preserve west > east viewports that cross the antimeridian; only pad zero-width boxes.
    if east == west:
        east = west + 0.01
    try:
        fingerprint = explore_data_fingerprint()
    except Exception:
        fingerprint = ""
    cache_key = (
        tuple(round(v, 5) for v in (south, north, west, east)),
        _zoom_bucket(zoom),
        fingerprint,
    )
    if fingerprint:
        cached = _EXPLORE_BUNDLE_CACHE.get(cache_key)
        if cached is not None:
            return cache_key, {**cached, "response_cache": True}
    bundle = _build_cached_bundle(south, north, west, east, zoom=zoom)
    if fingerprint:
        _EXPLORE_BUNDLE_CACHE[cache_key] = bundle
        return cache_key, {**bundle, "response_cache": False}
    return None, {**bundle, "response_cache": False}


def plan_explore_tiles(
    south: float,
    north: float,
    west: float,
    east: float,
    refresh: bool = False,
) -> dict[str, Any]:
    """
    Snap a viewport to fixed 0.08 deg world-grid tiles (ordered
    center-outward) and identify which tiles still need live scanning.

    Tiles only — deliberately no geometry. The old plan rebuilt up to
    600 discovered + unbounded library trails at full geometry on every
    pan before scanning could even start ("checking cached tiles" took
    seconds). Cached geometry is fetched separately (and in parallel)
    from get_cached_explore_bbox, decimated by zoom and response-cached.
    """
    step = TILE_SIZE_DEG
    # Antimeridian-crossing viewport (west > east, e.g. Fiji 179.5 -> -179.5):
    # unwrap east past +180 so the tile range is contiguous, then wrap tile
    # keys/bounds back into [-180, 180) when emitting them below.
    east_unwrapped = east + 360.0 if east < west else east
    min_ty = math.floor(south / step)
    max_ty = math.floor((north - 1e-9) / step)
    min_tx = math.floor(west / step)
    max_tx = math.floor((east_unwrapped - 1e-9) / step)
    if max_ty < min_ty:
        max_ty = min_ty
    if max_tx < min_tx:
        max_tx = min_tx

    mid_lat = (south + north) / 2.0
    mid_lon = (west + east_unwrapped) / 2.0

    # Cap tile-grid iteration radius around center so huge/world viewports
    # cannot allocate millions of tile dicts before slicing to MAX_PLAN_TILES.
    max_radius = int(math.ceil(math.sqrt(MAX_PLAN_TILES))) + 2
    center_ty = math.floor(mid_lat / step)
    center_tx = math.floor(mid_lon / step)
    min_ty = max(min_ty, center_ty - max_radius)
    max_ty = min(max_ty, center_ty + max_radius)
    min_tx = max(min_tx, center_tx - max_radius)
    max_tx = min(max_tx, center_tx + max_radius)

    raw_tiles: list[dict[str, Any]] = []
    for ty in range(min_ty, max_ty + 1):
        ts = round(ty * step, 5)
        tn = round((ty + 1) * step, 5)
        c_lat = (ts + tn) / 2.0
        for tx in range(min_tx, max_tx + 1):
            # Wrap unwrapped tile index back to the canonical grid
            # (4500 tiles of 0.08 deg span 360 deg) so keys match the
            # scanned-tile cache written from non-crossing viewports.
            tiles_per_world = round(360.0 / step)
            wrapped_tx = ((tx + tiles_per_world // 2) % tiles_per_world) - tiles_per_world // 2
            tw = round(wrapped_tx * step, 5)
            te = round((wrapped_tx + 1) * step, 5)
            c_lon = (tx * step + (tx + 1) * step) / 2.0
            dist2 = (c_lat - mid_lat) ** 2 + (c_lon - mid_lon) ** 2
            raw_tiles.append(
                {
                    "tile_key": f"g8:{wrapped_tx}:{ty}",
                    "south": ts,
                    "north": tn,
                    "west": tw,
                    "east": te,
                    "_dist2": dist2,
                }
            )

    raw_tiles.sort(key=lambda t: t["_dist2"])
    if len(raw_tiles) > MAX_PLAN_TILES:
        raw_tiles = raw_tiles[:MAX_PLAN_TILES]

    fresh = (
        set()
        if refresh
        else get_fresh_scanned_tiles([t["tile_key"] for t in raw_tiles], ttl_days=TILE_CACHE_TTL_DAYS)
    )

    tiles: list[dict[str, Any]] = []
    cached_count = 0
    for t in raw_tiles:
        is_cached = t["tile_key"] in fresh
        if is_cached:
            cached_count += 1
        tiles.append(
            {
                "tile_key": t["tile_key"],
                "south": t["south"],
                "north": t["north"],
                "west": t["west"],
                "east": t["east"],
                "cached": is_cached,
            }
        )

    return {
        "tile_size_deg": step,
        "total_tiles": len(tiles),
        "cached_tiles": cached_count,
        "missing_tiles": len(tiles) - cached_count,
        "tiles": tiles,
    }


def _cached_bbox_geojson(
    south: float, north: float, west: float, east: float, zoom: float | None = None
) -> dict[str, Any]:
    bundle = _build_cached_bundle(south, north, west, east, zoom=zoom)
    gj = bundle["geojson"]
    gj["_discovered_count"] = bundle["discovered_shown"]
    gj["_bundle_meta"] = {
        k: bundle[k]
        for k in (
            "count", "total", "discovered_shown", "discovered_total",
            "library_shown", "library_total", "truncated",
        )
    }
    return gj


def _persist_records_and_build_geojson(
    records: list[dict[str, Any]],
    south: float,
    north: float,
    west: float,
    east: float,
    tile_key: str | None,
    mark_scanned: bool,
    zoom: float | None = None,
) -> tuple[int, dict[str, Any]]:
    newly_cached = upsert_discovered_trails(records)
    if tile_key and mark_scanned:
        mark_tile_scanned(tile_key, south, north, west, east, len(records))
    gj = _cached_bbox_geojson(south, north, west, east, zoom=zoom)
    gj.pop("_discovered_count", None)
    gj.pop("_bundle_meta", None)
    return newly_cached, gj


async def explore_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    refresh: bool = False,
    tile_key: str | None = None,
    zoom: float | None = None,
) -> dict[str, Any]:
    lat_span = abs(north - south)
    lon_span = abs(east - west)
    if lat_span > MAX_BBOX_SPAN_DEG or lon_span > MAX_BBOX_SPAN_DEG:
        raise ValueError(
            "Selected area is too large. Zoom in closer (to roughly a 15–20 km window) before exploring."
        )

    # Check local SQLite tile/discovery cache first unless user explicitly requested Refresh
    if not refresh:
        if tile_key:
            if tile_key in get_fresh_scanned_tiles([tile_key], ttl_days=TILE_CACHE_TTL_DAYS):
                loop = asyncio.get_running_loop()
                gj = await loop.run_in_executor(
                    get_worker_pool(), _cached_bbox_geojson, south, north, west, east, zoom
                )
                gj.pop("_discovered_count", None)
                gj.pop("_bundle_meta", None)
                return {
                    "count": len(gj["features"]),
                    "from_cache": True,
                    "newly_cached": 0,
                    "source_counts": {},
                    "tile_key": tile_key,
                    "geojson": gj,
                }
        else:
            loop = asyncio.get_running_loop()
            gj = await loop.run_in_executor(
                get_worker_pool(), _cached_bbox_geojson, south, north, west, east, zoom
            )
            gj.pop("_bundle_meta", None)
            if gj.pop("_discovered_count", 0):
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
    tasks = _build_explore_tasks(client, south, north, west, east, country, state)
    results = await asyncio.gather(*(t[1] for t in tasks), return_exceptions=True)

    all_records: list[dict[str, Any]] = []
    source_counts: dict[str, int] = {}
    throttled_sources: list[str] = []
    osm_ok = False
    any_succeeded = False
    for (label, _), res in zip(tasks, results):
        if isinstance(res, _SourceThrottledError):
            source_counts[label] = 0
            throttled_sources.append(f"{label} ({res.status_code})")
            continue
        if isinstance(res, Exception):
            source_counts[label] = 0
            continue
        any_succeeded = True
        if label == "OpenStreetMap":
            osm_ok = True
        source_counts[label] = len(res)
        all_records.extend(res)

    # Only cache tile as scanned when OpenStreetMap succeeded so throttled OSM scans
    # don't permanently lock missing trails into the tile cache.
    loop = asyncio.get_running_loop()
    newly_cached, gj = await loop.run_in_executor(
        get_worker_pool(),
        lambda: _persist_records_and_build_geojson(
            all_records, south, north, west, east, tile_key,
            bool(osm_ok and any_succeeded), zoom=zoom,
        ),
    )

    return {
        "count": len(gj["features"]),
        "from_cache": False,
        "newly_cached": newly_cached,
        "source_counts": source_counts,
        "throttled_sources": throttled_sources,
        "tile_key": tile_key,
        "geojson": gj,
    }


def _wgs84_to_mercator(lon: float, lat: float) -> tuple[float, float]:
    clamped_lat = max(-85.0511, min(85.0511, lat))
    x = lon * 20037508.342789244 / 180.0
    y = math.log(math.tan((90.0 + clamped_lat) * math.pi / 360.0)) / (math.pi / 180.0)
    y = y * 20037508.342789244 / 180.0
    return x, y


async def _scan_waymarked_bbox(
    client: httpx.AsyncClient,
    theme: str,
    source: str,
    source_label: str,
    default_activity: str,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    host_key = f"wm_{theme}"
    _check_host_cooldown(host_key)
    sem = _get_host_semaphore(host_key)
    min_x, min_y = _wgs84_to_mercator(west, south)
    max_x, max_y = _wgs84_to_mercator(east, north)
    base_url = f"https://{theme}.waymarkedtrails.org"

    async with sem:
        try:
            resp = await client.get(
                f"{base_url}/api/v1/list/by_area",
                params={"bbox": f"{min_x:.1f},{min_y:.1f},{max_x:.1f},{max_y:.1f}", "limit": "20"},
                timeout=10.0,
            )
            if resp.status_code in (429, 503):
                _record_host_throttle(host_key, resp.status_code, resp.headers.get("Retry-After"))
                raise _SourceThrottledError(host_key, resp.status_code)
            if resp.status_code != 200:
                return []
            items = resp.json().get("results") or []
        except _SourceThrottledError:
            raise
        except Exception:
            return []

    relations = [it for it in items if it.get("type") == "relation" and it.get("id")]
    if not relations:
        return []
    # Prefer local/regional routes over huge continental super-routes so geometry fetches stay fast
    local_first = [r for r in relations if str(r.get("group") or "").upper() != "INT"]
    chosen = (local_first or relations)[:5]

    async def _fetch_one(it: dict[str, Any]) -> dict[str, Any] | None:
        rid = str(it["id"]).strip()
        name = str(it.get("name") or it.get("ref") or f"Route {rid}").strip()
        async with sem:
            try:
                dresp = await client.get(f"{base_url}/api/v1/details/relation/{rid}", timeout=6.0)
                if dresp.status_code in (429, 503):
                    _record_host_throttle(host_key, dresp.status_code, dresp.headers.get("Retry-After"))
                    return None
                if dresp.status_code != 200:
                    return None
                data = dresp.json()
            except Exception:
                return None
        def _parse_wm_route() -> dict[str, Any] | None:
            segments: list[list[tuple[float, float]]] = []
            _extract_linestrings(data.get("route") or {}, segments)
            if not segments:
                return None
            return _build_cache_record(
                source=source,
                source_id=rid,
                source_label=source_label,
                name=name,
                segments=segments,
                country=country,
                state=state,
                region=str(data.get("itinerary") or source_label).strip(),
                activities=[default_activity],
                url=f"{base_url}/#route?id={rid}",
            )

        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(get_worker_pool(), _parse_wm_route)

    fetched = await asyncio.gather(*(_fetch_one(it) for it in chosen))
    return [r for r in fetched if r]


def _parse_bc_features(feats, country, state):
    grouped: dict[str, dict[str, Any]] = {}
    for feat in feats:
        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "LineString" and len(coords) >= 2:
            paths = [coords]
        elif gtype == "MultiLineString" and coords:
            paths = [c for c in coords if len(c) >= 2]
        else:
            continue
        name = str(props.get("PROJECT_NAME") or props.get("MAP_LABEL") or "").strip()
        if not name:
            continue
        segs = [[(float(pt[1]), float(pt[0])) for pt in p if len(pt) >= 2] for p in paths]
        segs = [s for s in segs if len(s) >= 2]
        if not segs:
            continue
        key = name.lower()
        entry = grouped.get(key)
        if entry is None:
            entry = {
                "name": name,
                "oid": str(props.get("OBJECTID") or props.get("RMF_SKEY") or ""),
                "paths": [],
                "segments": [],
                "loc": str(props.get("SITE_LOCATION") or props.get("DISTRICT_NAME") or "BC Rec Trails").strip(),
            }
            grouped[key] = entry
        entry["paths"].extend(paths)
        entry["segments"].extend(segs)

    adapter = SOURCES["bc_trails"]
    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        sid = f"bc_{entry['oid']}"
        adapter._cache[sid] = {"name": entry["name"], "paths": entry["paths"]}
        rec = _build_cache_record(
            source="bc_trails",
            source_id=sid,
            source_label="BC Rec Trails",
            name=entry["name"],
            segments=entry["segments"],
            country=country or "Canada",
            state=state or "British Columbia",
            region=entry["loc"],
            activities=["Hiking"],
            url=adapter.website,
        )
        if rec:
            records.append(rec)
    return records



def _parse_swisstopo_features(feats, country, state):
    adapter = SOURCES["ch_swisstopo"]
    records: list[dict[str, Any]] = []
    seen: set[str] = set()
    for feat in feats:
        layer_id = str(feat.get("layerBodId") or "")
        fid = str(feat.get("featureId") or feat.get("id") or "").strip()
        if not fid or not layer_id:
            continue
        short_layer = layer_id.split(".")[-1]
        sid = f"ch_{short_layer}_{fid}"
        if sid in seen:
            continue
        seen.add(sid)

        props = feat.get("properties") or {}
        geom = feat.get("geometry") or {}
        gtype = geom.get("type")
        coords = geom.get("coordinates") or []
        if gtype == "LineString" and len(coords) >= 2:
            paths = [coords]
        elif gtype == "MultiLineString" and coords:
            paths = [c for c in coords if len(c) >= 2]
        else:
            continue
        segs = [[(float(pt[1]), float(pt[0])) for pt in p if len(pt) >= 2] for p in paths]
        segs = [s for s in segs if len(s) >= 2]
        if not segs:
            continue

        name = str(props.get("chmobil_title") or props.get("label") or f"Swiss Route {fid}").strip()
        is_mtb = "mountainbike" in short_layer
        adapter._cache[sid] = {"name": name, "paths": paths, "layer": layer_id, "fid": fid}
        rec = _build_cache_record(
            source="ch_swisstopo",
            source_id=sid,
            source_label="SwitzerlandMobility",
            name=name,
            segments=segs,
            country=country or "Switzerland",
            state=state,
            region="Mountainbikeland" if is_mtb else "Wanderland",
            activities=["Bike"] if is_mtb else ["Hiking"],
            url=adapter.website,
        )
        if rec:
            records.append(rec)
    return records



def _parse_norway_xml(xml_text, country, state):
    import xml.etree.ElementTree as ET
    from app.security import reject_xml_entities

    reject_xml_entities(xml_text)
    root = ET.fromstring(xml_text)
    ns = {
        "gml": "http://www.opengis.net/gml/3.2",
        "app": "http://skjema.geonorge.no/SOSI/produktspesifikasjon/TurOgFriluftsruter/20171210",
    }
    grouped: dict[str, dict[str, Any]] = {}
    for elem in root.findall(".//app:Fotrute", ns):
        name = (elem.findtext(".//app:rutenavn", "", ns) or "").strip()
        if not name:
            continue
        gid = elem.attrib.get("{http://www.opengis.net/gml/3.2}id") or name
        pos_elems = elem.findall(".//gml:posList", ns)
        paths: list[list[list[float]]] = []
        segs: list[list[tuple[float, float]]] = []
        for pe in pos_elems:
            nums = (pe.text or "").split()
            if len(nums) < 4:
                continue
            path_pts: list[list[float]] = []
            seg_pts: list[tuple[float, float]] = []
            for i in range(0, len(nums) - 1, 2):
                lon_v, lat_v = float(nums[i]), float(nums[i + 1])
                path_pts.append([lon_v, lat_v])
                seg_pts.append((lat_v, lon_v))
            if len(seg_pts) >= 2:
                paths.append(path_pts)
                segs.append(seg_pts)
        if not segs:
            continue
        key = name.lower()
        entry = grouped.get(key)
        if entry is None:
            entry = {"name": name, "oid": gid, "paths": [], "segments": []}
            grouped[key] = entry
        entry["paths"].extend(paths)
        entry["segments"].extend(segs)

    adapter = SOURCES["no_kartverket"]
    records: list[dict[str, Any]] = []
    for entry in grouped.values():
        sid = f"no_{re.sub(r'[^A-Za-z0-9_.-]+', '_', str(entry['oid']))}"
        adapter._cache[sid] = {"name": entry["name"], "paths": entry["paths"]}
        rec = _build_cache_record(
            source="no_kartverket",
            source_id=sid,
            source_label="Norway Turrutebasen",
            name=entry["name"],
            segments=entry["segments"],
            country=country or "Norway",
            state=state,
            region="Kartverket Turrutebasen",
            activities=["Hiking"],
            url=adapter.website,
        )
        if rec:
            records.append(rec)
    return records



async def _scan_bc_wfs_bbox(
    client: httpx.AsyncClient,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    _check_host_cooldown("bc")
    sem = _get_host_semaphore("bc")
    async with sem:
        try:
            resp = await client.get(
                _BC_WFS_URL,
                params={
                    "service": "WFS",
                    "version": "1.1.0",
                    "request": "GetFeature",
                    "typeName": "pub:WHSE_FOREST_TENURE.FTEN_RECREATION_LINES_SVW",
                    "outputFormat": "json",
                    "srsName": "EPSG:4326",
                    "maxFeatures": "200",
                    "bbox": f"{west},{south},{east},{north},EPSG:4326",
                },
                timeout=14.0,
            )
            if resp.status_code in (429, 503):
                _record_host_throttle("bc", resp.status_code, resp.headers.get("Retry-After"))
                raise _SourceThrottledError("bc", resp.status_code)
            if resp.status_code != 200:
                return []
            feats = resp.json().get("features") or []
        except _SourceThrottledError:
            raise
        except Exception:
            return []

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(get_worker_pool(), lambda: _parse_bc_features(feats, country, state))


async def _scan_swisstopo_bbox(
    client: httpx.AsyncClient,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:
    _check_host_cooldown("ch")
    sem = _get_host_semaphore("ch")
    async with sem:
        try:
            resp = await client.get(
                _SWISSTOPO_IDENTIFY_URL,
                params={
                    "geometryType": "esriGeometryEnvelope",
                    "geometry": f"{west},{south},{east},{north}",
                    "sr": "4326",
                    "layers": "all:ch.astra.wanderland,ch.astra.mountainbikeland",
                    "tolerance": "0",
                    "returnGeometry": "true",
                    "geometryFormat": "geojson",
                },
                timeout=12.0,
            )
            if resp.status_code in (429, 503):
                _record_host_throttle("ch", resp.status_code, resp.headers.get("Retry-After"))
                raise _SourceThrottledError("ch", resp.status_code)
            if resp.status_code != 200:
                return []
            feats = resp.json().get("results") or []
        except _SourceThrottledError:
            raise
        except Exception:
            return []

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(get_worker_pool(), lambda: _parse_swisstopo_features(feats, country, state))


async def _scan_norway_wfs_bbox(
    client: httpx.AsyncClient,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[dict[str, Any]]:

    _check_host_cooldown("no")
    sem = _get_host_semaphore("no")
    async with sem:
        try:
            resp = await client.get(
                _NORWAY_WFS_URL,
                params={
                    "service": "WFS",
                    "version": "2.0.0",
                    "request": "GetFeature",
                    "typeNames": "app:Fotrute",
                    "count": "120",
                    "srsName": "EPSG:4326",
                    "bbox": f"{south},{west},{north},{east},urn:ogc:def:crs:EPSG::4326",
                },
                timeout=14.0,
            )
            if resp.status_code in (429, 503):
                _record_host_throttle("no", resp.status_code, resp.headers.get("Retry-After"))
                raise _SourceThrottledError("no", resp.status_code)
            if resp.status_code != 200:
                return []
            xml_text = resp.text
        except _SourceThrottledError:
            raise
        except Exception:
            return []

    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(get_worker_pool(), lambda: _parse_norway_xml(xml_text, country, state))


def _build_explore_tasks(
    client: Any,
    south: float,
    north: float,
    west: float,
    east: float,
    country: str,
    state: str,
) -> list[tuple[str, Any]]:
    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    region = detect_region_from_coords(mid_lat, mid_lon, country, state)

    tasks: list[tuple[str, Any]] = [
        ("OpenStreetMap", _scan_osm_bbox(client, south, north, west, east, country, state)),
        (
            "Waymarked Hiking",
            _scan_waymarked_bbox(
                client,
                "hiking",
                "waymarked_hiking",
                "Waymarked Hiking",
                "Hiking",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
        (
            "Waymarked MTB",
            _scan_waymarked_bbox(
                client,
                "mtb",
                "waymarked_mtb",
                "Waymarked MTB",
                "Bike",
                south,
                north,
                west,
                east,
                country,
                state,
            ),
        ),
    ]
    # Query US federal GIS endpoints ONLY when exploring inside the United States
    if region.is_us:
        tasks.extend(
            [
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
        )
    if region.is_canada:
        tasks.append(
            (
                "Parks Canada",
                _scan_arcgis_bbox(
                    client,
                    _PARKS_CANADA_QUERY_URL,
                    "parks_canada",
                    "Parks Canada",
                    "pc",
                    "OBJECTID,Name_Official_e,Nom_Officiel_f,URL_e",
                    "Name_Official_e IS NOT NULL OR Nom_Officiel_f IS NOT NULL",
                    south,
                    north,
                    west,
                    east,
                    country or "Canada",
                    state,
                ),
            )
        )
    if region.is_bc:
        tasks.append(
            ("BC Rec Trails", _scan_bc_wfs_bbox(client, south, north, west, east, country, state))
        )
    if region.is_nz:
        tasks.append(
            (
                "NZ DOC",
                _scan_arcgis_bbox(
                    client,
                    _NZ_DOC_QUERY_URL,
                    "nz_doc",
                    "NZ DOC Tracks",
                    "nzdoc",
                    "OBJECTID,TechObjectName,SubObjectType,CharValue2,CharValue3,CharValue5,CharValue6",
                    "TechObjectName IS NOT NULL AND TechObjectName <> ''",
                    south,
                    north,
                    west,
                    east,
                    country or "New Zealand",
                    state,
                ),
            )
        )
    if region.is_qld:
        tasks.append(
            (
                "QLD Parks",
                _scan_arcgis_bbox(
                    client,
                    _QLD_PARKS_QUERY_URL,
                    "au_qld_parks",
                    "Queensland Parks",
                    "qld",
                    "objectid,name,subcat,material,ped,mtb,horse,traffic",
                    "name IS NOT NULL AND name <> ''",
                    south,
                    north,
                    west,
                    east,
                    country or "Australia",
                    state or "Queensland",
                ),
            )
        )
    if region.is_switzerland:
        tasks.append(
            ("SwitzerlandMobility", _scan_swisstopo_bbox(client, south, north, west, east, country, state))
        )
    if region.is_norway:
        tasks.append(
            ("Norway Turrutebasen", _scan_norway_wfs_bbox(client, south, north, west, east, country, state))
        )
    if region.is_uk:
        tasks.append(
            (
                "UK National Trails",
                _scan_arcgis_bbox(
                    client,
                    _UK_NATIONAL_TRAILS_QUERY_URL,
                    "uk_national_trails",
                    "UK National Trails",
                    "uknt",
                    "OBJECTID,Name",
                    "Name IS NOT NULL AND Name <> ''",
                    south,
                    north,
                    west,
                    east,
                    country or "United Kingdom",
                    state,
                ),
            )
        )
    return tasks


def _raw_records_to_geojson(
    records: list[dict[str, Any]],
    saved_keys: set[str],
    zoom: float | None = None,
) -> dict[str, Any]:
    normalized: list[dict[str, Any]] = []
    for r in records:
        geom = r.get("geojson")
        if isinstance(geom, str):
            try:
                geom = json.loads(geom)
            except Exception:
                continue
        acts = r.get("activities")
        if isinstance(acts, str):
            try:
                acts = json.loads(acts)
            except Exception:
                acts = ["Hiking"]
        normalized.append({**r, "geojson": geom, "activities": acts})
    gj = _rows_to_geojson(normalized, saved_keys, bbox=None, zoom=zoom)
    gj.pop("_library_total", None)
    gj.pop("_library_shown", None)
    return gj


async def stream_explore_bbox(
    south: float,
    north: float,
    west: float,
    east: float,
    refresh: bool = False,
    tile_key: str | None = None,
    zoom: float | None = None,
):
    """
    Async generator that streams per-source results for a single Explore tile as each
    GIS source (OpenStreetMap, USFS, NPS, USGS, BLM) finishes, so trails appear on the
    map immediately instead of waiting for the slowest source on the tile.
    """
    lat_span = abs(north - south)
    lon_span = abs(east - west)
    if lat_span > MAX_BBOX_SPAN_DEG or lon_span > MAX_BBOX_SPAN_DEG:
        raise ValueError(
            "Selected area is too large. Zoom in closer (to roughly a 15–20 km window) before exploring."
        )

    if not refresh and tile_key:
        if tile_key in get_fresh_scanned_tiles([tile_key], ttl_days=TILE_CACHE_TTL_DAYS):
            loop = asyncio.get_running_loop()
            gj = await loop.run_in_executor(
                get_worker_pool(), _cached_bbox_geojson, south, north, west, east, zoom
            )
            gj.pop("_discovered_count", None)
            gj.pop("_bundle_meta", None)
            yield {
                "event": "done",
                "count": len(gj["features"]),
                "from_cache": True,
                "newly_cached": 0,
                "source_counts": {},
                "throttled_sources": [],
                "tile_key": tile_key,
                "geojson": gj,
            }
            return

    mid_lat = (south + north) / 2.0
    mid_lon = (west + east) / 2.0
    country, state = reverse_geocode_offline(mid_lat, mid_lon)

    client = get_async_client()
    raw_tasks = _build_explore_tasks(client, south, north, west, east, country, state)
    labels = [lbl for lbl, _ in raw_tasks]
    total_sources = len(raw_tasks)

    yield {
        "event": "start",
        "tile_key": tile_key,
        "sources": labels,
        "total_sources": total_sources,
    }

    async def _run_labeled(label: str, coro: Any) -> tuple[str, Any]:
        try:
            res = await coro
            return label, res
        except Exception as exc:
            return label, exc

    running = [asyncio.create_task(_run_labeled(lbl, coro)) for lbl, coro in raw_tasks]

    source_counts: dict[str, int] = {}
    throttled_sources: list[str] = []
    osm_ok = False
    any_succeeded = False
    total_records = 0
    newly_cached = 0
    done_sources = 0

    try:
        for fut in asyncio.as_completed(running):
            label, res = await fut
            done_sources += 1
            if isinstance(res, _SourceThrottledError):
                source_counts[label] = 0
                t_str = f"{label} ({res.status_code})"
                throttled_sources.append(t_str)
                yield {
                    "event": "source",
                    "tile_key": tile_key,
                    "source": label,
                    "done_sources": done_sources,
                    "total_sources": total_sources,
                    "count": 0,
                    "throttled": t_str,
                    "geojson": {"type": "FeatureCollection", "features": []},
                }
                continue
            if isinstance(res, Exception):
                source_counts[label] = 0
                yield {
                    "event": "source",
                    "tile_key": tile_key,
                    "source": label,
                    "done_sources": done_sources,
                    "total_sources": total_sources,
                    "count": 0,
                    "throttled": None,
                    "geojson": {"type": "FeatureCollection", "features": []},
                }
                continue

            any_succeeded = True
            if label == "OpenStreetMap":
                osm_ok = True
            source_counts[label] = len(res)
            total_records += len(res)
            if res:
                def _persist_and_convert(records=res):
                    saved = get_existing_source_keys_for(
                        r.get("cache_key") for r in records
                    )
                    return upsert_discovered_trails(records), _raw_records_to_geojson(
                        records, saved, zoom=zoom
                    )

                loop = asyncio.get_running_loop()
                added, gj = await loop.run_in_executor(get_worker_pool(), _persist_and_convert)
                newly_cached += added
            else:
                gj = {"type": "FeatureCollection", "features": []}

            yield {
                "event": "source",
                "tile_key": tile_key,
                "source": label,
                "done_sources": done_sources,
                "total_sources": total_sources,
                "count": len(res),
                "throttled": None,
                "geojson": gj,
            }
    except BaseException:
        for t in running:
            if not t.done():
                t.cancel()
        raise

    if tile_key and osm_ok and any_succeeded:
        mark_tile_scanned(tile_key, south, north, west, east, total_records)

    yield {
        "event": "done",
        "tile_key": tile_key,
        "from_cache": False,
        "newly_cached": newly_cached,
        "source_counts": source_counts,
        "throttled_sources": throttled_sources,
    }
