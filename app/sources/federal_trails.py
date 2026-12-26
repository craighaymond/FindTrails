from __future__ import annotations

import re
from typing import Any

import gpxpy.gpx
import httpx

from app.bounded_cache import BoundedTTLCache
from app.geocoder import reverse_geocode_batch
from app.gpx_utils import chain_segments, haversine_m
from app.http_client import get_async_client
from app.sources.base import SearchResult, SourceAdapter, strip_stopwords

_NPS_QUERY_URL = (
    "https://mapservices.nps.gov/arcgis/rest/services/"
    "NationalDatasets/NPS_Public_Trails/FeatureServer/0/query"
)
_USFS_QUERY_URL = (
    "https://apps.fs.usda.gov/arcx/rest/services/"
    "EDW/EDW_TrailNFSPublish_01/MapServer/0/query"
)
_USGS_QUERY_URL = (
    "https://carto.nationalmap.gov/arcgis/rest/services/"
    "transportation/MapServer/37/query"
)
_BLM_QUERY_URL = (
    "https://gis.blm.gov/arcgis/rest/services/"
    "transportation/BLM_Natl_GTLF_Public_Display/MapServer/0/query"
)

_TRAIL_CLASS_LABELS = {
    "1": "Class 1 (Primitive / Minimally Developed)",
    "2": "Class 2 (Moderately Developed)",
    "3": "Class 3 (Developed)",
    "4": "Class 4 (Highly Developed)",
    "5": "Class 5 (Fully Developed)",
    "TC1": "Class 1 (Primitive)",
    "TC2": "Class 2 (Moderate)",
    "TC3": "Class 3 (Developed)",
    "TC4": "Class 4 (Highly Developed)",
    "TC5": "Class 5 (Fully Developed)",
}


def _clean_sql_term(query: str) -> str:
    stripped = strip_stopwords(query) or query
    cleaned = re.sub(r"[^A-Za-z0-9 \-']", " ", stripped or "").strip()
    cleaned = re.sub(r"\s+", " ", cleaned)
    return cleaned.replace("'", "''").upper()


async def _geocode_bbox(
    client: httpx.AsyncClient, query: str
) -> tuple[float, float, float, float] | None:
    try:
        from app.sources.osm_park import _score_place

        candidates: list[dict[str, Any]] = []
        resp = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={"q": query, "format": "jsonv2", "limit": 8},
        )
        if resp.status_code == 200:
            candidates.extend(resp.json() or [])

        best_initial = max((_score_place(p) for p in candidates), default=-999)
        if best_initial < 30 and "park" not in query.lower():
            resp2 = await client.get(
                "https://nominatim.openstreetmap.org/search",
                params={"q": f"{query} park", "format": "jsonv2", "limit": 6},
            )
            if resp2.status_code == 200:
                candidates.extend(resp2.json() or [])

        candidates = [c for c in candidates if c.get("boundingbox")]
        if not candidates:
            return None
        candidates.sort(key=_score_place, reverse=True)
        bb = candidates[0]["boundingbox"]
        south, north, west, east = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
        pad = 0.08
        return (south - pad, north + pad, west - pad, east + pad)
    except Exception:
        return None


def _paths_length_km(paths: list[list[list[float]]]) -> float:
    total_m = 0.0
    for path in paths:
        for i in range(1, len(path)):
            lon1, lat1 = path[i - 1][0], path[i - 1][1]
            lon2, lat2 = path[i][0], path[i][1]
            total_m += haversine_m(lat1, lon1, lat2, lon2)
    return total_m / 1000.0


def _paths_to_gpx(name: str, paths: list[list[list[float]]], creator: str) -> bytes:
    gpx = gpxpy.gpx.GPX()
    gpx.creator = creator
    gpx.name = name

    # Convert ArcGIS [lon, lat, (ele)] -> (lat, lon, ele) and chain segments end-to-end
    raw_segs: list[list[tuple[float, float, float | None]]] = []
    for path in paths:
        pts: list[tuple[float, float, float | None]] = []
        for pt in path:
            if len(pt) >= 2:
                lon, lat = float(pt[0]), float(pt[1])
                ele = float(pt[2]) if len(pt) >= 3 and pt[2] is not None else None
                pts.append((lat, lon, ele))
        if len(pts) >= 2:
            raw_segs.append(pts)

    track = gpxpy.gpx.GPXTrack(name=name)
    gpx.tracks.append(track)
    for seg_pts in chain_segments(raw_segs):
        seg = gpxpy.gpx.GPXTrackSegment()
        for lat, lon, ele in seg_pts:
            seg.points.append(gpxpy.gpx.GPXTrackPoint(latitude=lat, longitude=lon, elevation=ele))
        if seg.points:
            track.segments.append(seg)

    return gpx.to_xml().encode("utf-8")


def _friendly_trail_class(raw: Any) -> str:
    if raw is None:
        return ""
    s = str(raw).strip()
    if not s:
        return ""
    for key, label in _TRAIL_CLASS_LABELS.items():
        if s.upper().startswith(key):
            return label
    return s


class NPSTrailsAdapter(SourceAdapter):
    source_id = "nps_trails"
    label = "National Park Service — Official Trails (US)"
    website = "https://www.nps.gov"
    description = (
        "Official U.S. National Park Service trails (e.g. 'Grand Canyon', 'Saguaro', 'Zion', 'Yosemite', "
        "'Bright Angel'). Public-domain federal GIS data converted cleanly to GPX."
    )

    def __init__(self) -> None:
        self._cache: BoundedTTLCache[str, dict[str, Any]] = BoundedTTLCache(maxsize=500, ttl_seconds=3600.0)

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        term = _clean_sql_term(query)
        if not term:
            return []

        where = (
            f"(UPPER(TRLNAME) LIKE '%{term}%' OR UPPER(UNITNAME) LIKE '%{term}%' "
            f"OR UPPER(TRLALTNAME) LIKE '%{term}%')"
        )
        params = {
            "where": where,
            "outFields": "OBJECTID,TRLNAME,TRLALTNAME,UNITNAME,TRLSURFACE,TRLCLASS,TRLUSE,TRLTYPE,TRLSTATUS",
            "returnGeometry": "true",
            "maxAllowableOffset": "0.00005",  # ~5 m server-side simplification
            "geometryPrecision": "6",
            "outSR": "4326",
            "resultRecordCount": str(min(max_results * 3, 1000)),
            "f": "json",
        }

        client = get_async_client()
        resp = await client.get(_NPS_QUERY_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
        features = payload.get("features") or []

        # Spatial fallback: geocode the query and search NPS trails within its bounding box
        if not features:
            bbox = await _geocode_bbox(client, query)
            if bbox:
                sp_params = {
                    **params,
                    "where": "1=1",
                    "geometry": f"{bbox[2]},{bbox[0]},{bbox[3]},{bbox[1]}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                }
                resp2 = await client.get(_NPS_QUERY_URL, params=sp_params)
                if resp2.status_code == 200:
                    features = resp2.json().get("features") or []

        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        for feat in features:
            attrs = feat.get("attributes") or {}
            geom = feat.get("geometry") or {}
            paths = geom.get("paths") or []
            if not paths:
                continue

            name = (attrs.get("TRLNAME") or attrs.get("TRLALTNAME") or "").strip()
            park = (attrs.get("UNITNAME") or "").strip()
            if not name:
                continue

            key = (park.lower(), name.lower())
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": name,
                    "park": park,
                    "object_ids": [],
                    "paths": [],
                    "surface": (attrs.get("TRLSURFACE") or "").strip(),
                    "trail_class": (attrs.get("TRLCLASS") or "").strip(),
                    "use": (attrs.get("TRLUSE") or "").strip(),
                    "trail_type": (attrs.get("TRLTYPE") or "").strip(),
                    "status": (attrs.get("TRLSTATUS") or "").strip(),
                }
                grouped[key] = entry

            entry["object_ids"].append(str(attrs.get("OBJECTID", "")))
            entry["paths"].extend(paths)

        ordered_entries = []
        for entry in sorted(grouped.values(), key=lambda x: (x["park"].lower(), x["name"].lower())):
            dist_km = _paths_length_km(entry["paths"])
            if dist_km < 0.05:
                continue
            ordered_entries.append((entry, dist_km))
            if len(ordered_entries) >= max_results:
                break

        coords = [(float(e["paths"][0][0][1]), float(e["paths"][0][0][0])) for e, _ in ordered_entries]
        locs = reverse_geocode_batch(coords)

        results: list[SearchResult] = []
        for (entry, dist_km), (country, state) in zip(ordered_entries, locs):
            first_pt = entry["paths"][0][0]
            last_pt = entry["paths"][-1][-1]
            lon, lat = float(first_pt[0]), float(first_pt[1])

            is_loop = (
                "loop" in entry["name"].lower()
                or (
                    dist_km > 0.3
                    and haversine_m(lat, lon, float(last_pt[1]), float(last_pt[0])) <= 180.0
                )
            )
            sid = f"nps_{entry['object_ids'][0]}"
            self._cache[sid] = entry

            activities = [a.strip() for a in re.split(r"[,;/|]+", entry["use"]) if a.strip()]
            desc_parts = [p for p in (entry["park"], entry["status"], f"{len(entry['paths'])} segs") if p]

            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region=entry["park"],
                    country=country,
                    state=state,
                    distance_km=round(dist_km, 2),
                    elevation_gain_m=None,
                    category=entry["trail_type"] or "NPS Trail",
                    difficulty=_friendly_trail_class(entry["trail_class"]),
                    route_type="Loop" if is_loop else "Trail",
                    surface=entry["surface"],
                    activities=activities[:4],
                    description=" • ".join(desc_parts),
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url="https://www.nps.gov",
                )
            )
            if len(results) >= max_results:
                break

        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "NPS Trail") -> tuple[bytes, str]:
        entry = self._cache.get(item_id)
        if entry is not None:
            name = entry["name"] or fallback_name
            return _paths_to_gpx(name, entry["paths"], "FindTrails (NPS Official Trails)"), f"{name}.gpx"

        oid = re.sub(r"^nps_", "", str(item_id or "").strip())
        if not oid.isdigit():
            raise ValueError(f"Invalid NPS trail ID: {item_id!r}")
        params = {
            "objectIds": oid,
            "outFields": "TRLNAME,UNITNAME",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
        }
        client = get_async_client()  # shared keep-alive client
        resp = await client.get(_NPS_QUERY_URL, params=params)
        resp.raise_for_status()
        feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"NPS trail {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = (attrs.get("TRLNAME") or fallback_name).strip()
        return _paths_to_gpx(name, paths, "FindTrails (NPS Official Trails)"), f"{name}.gpx"


class USFSTrailsAdapter(SourceAdapter):
    source_id = "usfs_trails"
    label = "U.S. Forest Service — National Forest Trails (US)"
    website = "https://www.fs.usda.gov"
    description = (
        "Official USDA Forest Service backcountry trails nationwide (e.g. 'Superstition', 'Dutchman', "
        "'Sedona', 'Sycamore', 'Arizona Trail'). Public-domain federal GIS data converted to GPX."
    )

    def __init__(self) -> None:
        self._cache: BoundedTTLCache[str, dict[str, Any]] = BoundedTTLCache(maxsize=500, ttl_seconds=3600.0)

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        term = _clean_sql_term(query)
        if not term:
            return []

        where = (
            f"(UPPER(trail_name) LIKE '%{term}%' OR UPPER(special_mgmt_area) LIKE '%{term}%' "
            f"OR UPPER(national_trail_designation) LIKE '%{term}%')"
        )
        params = {
            "where": where,
            "outFields": (
                "objectid,trail_name,trail_no,trail_type,trail_class,trail_surface,"
                "typical_trail_grade,special_mgmt_area,national_trail_designation,"
                "allowed_terra_use,gis_miles"
            ),
            "returnGeometry": "true",
            "maxAllowableOffset": "0.00005",  # ~5 m server-side simplification
            "geometryPrecision": "6",
            "outSR": "4326",
            "resultRecordCount": str(min(max_results * 3, 1000)),
            "f": "json",
        }

        client = get_async_client()
        resp = await client.get(_USFS_QUERY_URL, params=params)
        resp.raise_for_status()
        payload = resp.json()
        features = payload.get("features") or []

        # Spatial fallback: geocode the park/area and fetch all USFS trails nearby
        if not features:
            bbox = await _geocode_bbox(client, query)
            if bbox:
                sp_params = {
                    **params,
                    "where": "1=1",
                    "geometry": f"{bbox[2]},{bbox[0]},{bbox[3]},{bbox[1]}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                }
                resp2 = await client.get(_USFS_QUERY_URL, params=sp_params)
                if resp2.status_code == 200:
                    features = resp2.json().get("features") or []

        grouped: dict[tuple[str, str], dict[str, Any]] = {}

        for feat in features:
            attrs = feat.get("attributes") or {}
            geom = feat.get("geometry") or {}
            paths = geom.get("paths") or []
            if not paths:
                continue

            name = str(attrs.get("trail_name") or "").strip()
            tno = str(attrs.get("trail_no") or "").strip()
            if not name:
                continue

            key = (name.lower(), tno.lower())
            entry = grouped.get(key)
            if entry is None:
                desig = str(attrs.get("national_trail_designation") or "").strip()
                if desig.isdigit():
                    desig = ""
                entry = {
                    "name": name,
                    "trail_no": tno,
                    "object_ids": [],
                    "paths": [],
                    "area": str(attrs.get("special_mgmt_area") or "").strip(),
                    "designation": desig,
                    "surface": str(attrs.get("trail_surface") or "").strip(),
                    "trail_class": str(attrs.get("trail_class") or "").strip(),
                    "grade": str(attrs.get("typical_trail_grade") or "").strip(),
                    "use": str(attrs.get("allowed_terra_use") or "").strip(),
                    "trail_type": str(attrs.get("trail_type") or "").strip(),
                }
                grouped[key] = entry

            entry["object_ids"].append(str(attrs.get("objectid", "")))
            entry["paths"].extend(paths)

        ordered_entries = []
        for entry in sorted(grouped.values(), key=lambda x: x["name"].lower()):
            dist_km = _paths_length_km(entry["paths"])
            if dist_km < 0.05:
                continue
            ordered_entries.append((entry, dist_km))
            if len(ordered_entries) >= max_results:
                break

        coords = [(float(e["paths"][0][0][1]), float(e["paths"][0][0][0])) for e, _ in ordered_entries]
        locs = reverse_geocode_batch(coords)

        results: list[SearchResult] = []
        for (entry, dist_km), (country, state) in zip(ordered_entries, locs):
            first_pt = entry["paths"][0][0]
            last_pt = entry["paths"][-1][-1]
            lon, lat = float(first_pt[0]), float(first_pt[1])

            is_loop = (
                "loop" in entry["name"].lower()
                or (
                    dist_km > 0.3
                    and haversine_m(lat, lon, float(last_pt[1]), float(last_pt[0])) <= 180.0
                )
            )
            sid = f"usfs_{entry['object_ids'][0]}"
            self._cache[sid] = entry

            display_name = (
                f"{entry['name']} (#{entry['trail_no']})"
                if entry["trail_no"] and entry["trail_no"] not in entry["name"]
                else entry["name"]
            )
            usfs_use_map = {
                "1": "Hiking",
                "2": "Horse",
                "3": "Bike",
                "4": "Motorcycle",
                "5": "ATV",
                "6": "4WD",
            }
            use_raw = entry["use"].strip()
            if use_raw.isdigit():
                activities = [usfs_use_map[ch] for ch in use_raw if ch in usfs_use_map]
            else:
                activities = [
                    a.strip().title()
                    for a in re.split(r"[,;/|]+", use_raw)
                    if a.strip() and a.strip().upper() != "NONE"
                ]
            desc_parts = [
                p
                for p in (
                    entry["designation"],
                    entry["area"],
                    f"Grade: {entry['grade']}" if entry["grade"] else "",
                    f"{len(entry['paths'])} segs",
                )
                if p
            ]

            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=display_name,
                    region=entry["area"] or entry["designation"] or "National Forest",
                    country=country,
                    state=state,
                    distance_km=round(dist_km, 2),
                    elevation_gain_m=None,
                    category=entry["trail_type"] or "USFS Trail",
                    difficulty=_friendly_trail_class(entry["trail_class"]),
                    route_type="Loop" if is_loop else "Trail",
                    surface=entry["surface"].title() if entry["surface"] else "",
                    activities=activities[:4],
                    description=" • ".join(desc_parts),
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url="https://www.fs.usda.gov",
                )
            )
            if len(results) >= max_results:
                break

        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "USFS Trail") -> tuple[bytes, str]:
        entry = self._cache.get(item_id)
        if entry is not None:
            name = entry["name"] or fallback_name
            return _paths_to_gpx(name, entry["paths"], "FindTrails (USFS Official Trails)"), f"{name}.gpx"

        oid = re.sub(r"^usfs_", "", str(item_id or "").strip())
        if not oid.isdigit():
            raise ValueError(f"Invalid USFS trail ID: {item_id!r}")
        params = {
            "objectIds": oid,
            "outFields": "trail_name,trail_no",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
        }
        client = get_async_client()  # shared keep-alive client
        resp = await client.get(_USFS_QUERY_URL, params=params)
        resp.raise_for_status()
        feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"USFS trail {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = (attrs.get("trail_name") or fallback_name).strip()
        return _paths_to_gpx(name, paths, "FindTrails (USFS Official Trails)"), f"{name}.gpx"


class USGSTrailsAdapter(SourceAdapter):
    source_id = "usgs_trails"
    label = "USGS — National Digital Trails (US)"
    website = "https://www.usgs.gov/core-science-systems/ngp/national-digital-trails"
    description = (
        "Official USGS National Digital Trails aggregating federal, state, and local public trails "
        "across the United States (includes State Parks, National Scenic Trails, and local parks)."
    )

    def __init__(self) -> None:
        self._cache: BoundedTTLCache[str, dict[str, Any]] = BoundedTTLCache(maxsize=500, ttl_seconds=3600.0)

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        term = _clean_sql_term(query)
        if not term:
            return []

        where = f"(UPPER(name) LIKE '%{term}%' OR UPPER(namealternate) LIKE '%{term}%')"
        params = {
            "where": where,
            "outFields": "objectid,name,namealternate,trailnumber,trailsurface,routetype,pets,ebike,livestock,seasonopen",
            "returnGeometry": "true",
            "maxAllowableOffset": "0.00005",  # ~5 m server-side simplification
            "geometryPrecision": "6",
            "outSR": "4326",
            "resultRecordCount": str(min(max_results * 3, 800)),
            "f": "json",
        }

        client = get_async_client()
        resp = await client.get(_USGS_QUERY_URL, params=params)
        resp.raise_for_status()
        features = resp.json().get("features") or []

        if not features:
            bbox = await _geocode_bbox(client, query)
            if bbox:
                sp_params = {
                    **params,
                    "where": "name IS NOT NULL AND name <> ''",
                    "geometry": f"{bbox[2]},{bbox[0]},{bbox[3]},{bbox[1]}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                }
                resp2 = await client.get(_USGS_QUERY_URL, params=sp_params)
                if resp2.status_code == 200:
                    features = resp2.json().get("features") or []

        grouped: dict[tuple[str, str], dict[str, Any]] = {}
        for feat in features:
            attrs = feat.get("attributes") or {}
            paths = (feat.get("geometry") or {}).get("paths") or []
            if not paths:
                continue
            name = str(attrs.get("name") or attrs.get("namealternate") or "").strip()
            tno = str(attrs.get("trailnumber") or "").strip()
            if not name:
                continue

            key = (name.lower(), tno.lower())
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": name,
                    "trail_no": tno,
                    "object_ids": [],
                    "paths": [],
                    "surface": str(attrs.get("trailsurface") or "").strip(),
                    "route_type_raw": str(attrs.get("routetype") or "").strip(),
                    "pets": str(attrs.get("pets") or "").strip(),
                    "ebike": str(attrs.get("ebike") or "").strip(),
                    "livestock": str(attrs.get("livestock") or "").strip(),
                    "season": str(attrs.get("seasonopen") or "").strip(),
                }
                grouped[key] = entry
            entry["object_ids"].append(str(attrs.get("objectid", "")))
            entry["paths"].extend(paths)

        ordered_entries = []
        for entry in sorted(grouped.values(), key=lambda x: x["name"].lower()):
            dist_km = _paths_length_km(entry["paths"])
            if dist_km < 0.08:
                continue
            ordered_entries.append((entry, dist_km))
            if len(ordered_entries) >= max_results:
                break

        coords = [(float(e["paths"][0][0][1]), float(e["paths"][0][0][0])) for e, _ in ordered_entries]
        locs = reverse_geocode_batch(coords)

        results: list[SearchResult] = []
        for (entry, dist_km), (country, state) in zip(ordered_entries, locs):
            first_pt = entry["paths"][0][0]
            last_pt = entry["paths"][-1][-1]
            lon, lat = float(first_pt[0]), float(first_pt[1])

            is_loop = (
                "loop" in entry["name"].lower()
                or (
                    dist_km > 0.3
                    and haversine_m(lat, lon, float(last_pt[1]), float(last_pt[0])) <= 180.0
                )
            )
            sid = f"usgs_{entry['object_ids'][0]}"
            self._cache[sid] = entry

            display_name = (
                f"{entry['name']} (#{entry['trail_no']})"
                if entry["trail_no"] and entry["trail_no"] not in entry["name"]
                else entry["name"]
            )
            activities = ["Hiking"]
            if entry["pets"].lower() in ("yes", "y", "leashed"):
                activities.append("Dogs OK")
            if entry["ebike"].lower() in ("yes", "y"):
                activities.append("E-Bike")
            if entry["livestock"].lower() in ("yes", "y"):
                activities.append("Horse")

            desc_parts = [
                p
                for p in (
                    entry["route_type_raw"],
                    f"Season: {entry['season']}" if entry["season"] else "",
                    f"{len(entry['paths'])} segs",
                )
                if p
            ]

            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=display_name,
                    region="USGS National Digital Trails",
                    country=country,
                    state=state,
                    distance_km=round(dist_km, 2),
                    elevation_gain_m=None,
                    category=entry["route_type_raw"] or "USGS Trail",
                    route_type="Loop" if is_loop else "Trail",
                    surface=entry["surface"].title() if entry["surface"] else "",
                    activities=activities,
                    description=" • ".join(desc_parts),
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url="https://apps.nationalmap.gov/trails/",
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "USGS Trail") -> tuple[bytes, str]:
        entry = self._cache.get(item_id)
        if entry is not None:
            name = entry["name"] or fallback_name
            return _paths_to_gpx(name, entry["paths"], "FindTrails (USGS National Digital Trails)"), f"{name}.gpx"

        oid = re.sub(r"^usgs_", "", str(item_id or "").strip())
        if not oid.isdigit():
            raise ValueError(f"Invalid USGS trail ID: {item_id!r}")
        params = {
            "objectIds": oid,
            "outFields": "name",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
        }
        client = get_async_client()  # shared keep-alive client
        resp = await client.get(_USGS_QUERY_URL, params=params)
        resp.raise_for_status()
        feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"USGS trail {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("name") or fallback_name).strip()
        return _paths_to_gpx(name, paths, "FindTrails (USGS National Digital Trails)"), f"{name}.gpx"


class BLMTrailsAdapter(SourceAdapter):
    source_id = "blm_trails"
    label = "BLM — Bureau of Land Management Trails (US)"
    website = "https://www.blm.gov"
    description = (
        "Official Bureau of Land Management (BLM) public lands trails & backcountry routes across the "
        "American West (Arizona, Utah, Colorado, Nevada, New Mexico, California, etc.)."
    )

    def __init__(self) -> None:
        self._cache: BoundedTTLCache[str, dict[str, Any]] = BoundedTTLCache(maxsize=500, ttl_seconds=3600.0)

    async def search(self, query: str, max_results: int = 250) -> list[SearchResult]:
        term = _clean_sql_term(query)
        if not term:
            return []

        where = f"UPPER(ROUTE_PRMRY_NM) LIKE '%{term}%'"
        params = {
            "where": where,
            "outFields": "OBJECTID,ROUTE_PRMRY_NM,ADMIN_ST,OBSRVE_SRFCE_TYPE,PLAN_MODE_TRNSPRT,PLAN_ALLOW_MODE_TRNSPRT,PLAN_ASSET_CLASS",
            "returnGeometry": "true",
            "maxAllowableOffset": "0.00005",  # ~5 m server-side simplification
            "geometryPrecision": "6",
            "outSR": "4326",
            "resultRecordCount": str(min(max_results * 3, 600)),
            "f": "json",
        }

        client = get_async_client()
        resp = await client.get(_BLM_QUERY_URL, params=params)
        resp.raise_for_status()
        features = resp.json().get("features") or []

        if not features:
            bbox = await _geocode_bbox(client, query)
            if bbox:
                sp_params = {
                    **params,
                    "where": "ROUTE_PRMRY_NM IS NOT NULL AND ROUTE_PRMRY_NM <> ''",
                    "geometry": f"{bbox[2]},{bbox[0]},{bbox[3]},{bbox[1]}",
                    "geometryType": "esriGeometryEnvelope",
                    "inSR": "4326",
                    "spatialRel": "esriSpatialRelIntersects",
                }
                resp2 = await client.get(_BLM_QUERY_URL, params=sp_params)
                if resp2.status_code == 200:
                    features = resp2.json().get("features") or []

        grouped: dict[str, dict[str, Any]] = {}
        for feat in features:
            attrs = feat.get("attributes") or {}
            paths = (feat.get("geometry") or {}).get("paths") or []
            if not paths:
                continue
            name = str(attrs.get("ROUTE_PRMRY_NM") or "").strip()
            if not name or name.lower() in ("unknown", "unnamed", "none"):
                continue

            key = name.lower()
            entry = grouped.get(key)
            if entry is None:
                entry = {
                    "name": name,
                    "object_ids": [],
                    "paths": [],
                    "admin_st": str(attrs.get("ADMIN_ST") or "").strip(),
                    "surface": str(attrs.get("OBSRVE_SRFCE_TYPE") or "").strip(),
                    "mode": str(attrs.get("PLAN_MODE_TRNSPRT") or "").strip(),
                    "asset_class": str(attrs.get("PLAN_ASSET_CLASS") or "").strip(),
                }
                grouped[key] = entry
            entry["object_ids"].append(str(attrs.get("OBJECTID", "")))
            entry["paths"].extend(paths)

        ordered_entries = []
        for entry in sorted(grouped.values(), key=lambda x: x["name"].lower()):
            dist_km = _paths_length_km(entry["paths"])
            if dist_km < 0.08:
                continue
            ordered_entries.append((entry, dist_km))
            if len(ordered_entries) >= max_results:
                break

        coords = [(float(e["paths"][0][0][1]), float(e["paths"][0][0][0])) for e, _ in ordered_entries]
        locs = reverse_geocode_batch(coords)

        results: list[SearchResult] = []
        for (entry, dist_km), (country, state) in zip(ordered_entries, locs):
            first_pt = entry["paths"][0][0]
            last_pt = entry["paths"][-1][-1]
            lon, lat = float(first_pt[0]), float(first_pt[1])

            is_loop = (
                "loop" in entry["name"].lower()
                or (
                    dist_km > 0.3
                    and haversine_m(lat, lon, float(last_pt[1]), float(last_pt[0])) <= 180.0
                )
            )
            sid = f"blm_{entry['object_ids'][0]}"
            self._cache[sid] = entry

            activities = [a.strip() for a in re.split(r"[,;/|]+", entry["mode"]) if a.strip() and a.strip().lower() != "unknown"]
            desc_parts = [p for p in (entry["asset_class"], f"{len(entry['paths'])} segs") if p]

            results.append(
                SearchResult(
                    source=self.source_id,
                    source_id=sid,
                    name=entry["name"],
                    region=f"BLM Public Lands ({entry['admin_st']})" if entry["admin_st"] else "BLM Public Lands",
                    country=country,
                    state=state,
                    distance_km=round(dist_km, 2),
                    elevation_gain_m=None,
                    category=entry["asset_class"] or "BLM Route",
                    route_type="Loop" if is_loop else "Trail",
                    surface=entry["surface"].title() if entry["surface"] and entry["surface"].lower() != "unknown" else "",
                    activities=activities[:4],
                    description=" • ".join(desc_parts),
                    lat=round(lat, 5),
                    lon=round(lon, 5),
                    url="https://www.blm.gov",
                )
            )
            if len(results) >= max_results:
                break
        return results

    async def download_gpx(self, item_id: str, fallback_name: str = "BLM Route") -> tuple[bytes, str]:
        entry = self._cache.get(item_id)
        if entry is not None:
            name = entry["name"] or fallback_name
            return _paths_to_gpx(name, entry["paths"], "FindTrails (BLM Public Lands)"), f"{name}.gpx"

        oid = re.sub(r"^blm_", "", str(item_id or "").strip())
        if not oid.isdigit():
            raise ValueError(f"Invalid BLM route ID: {item_id!r}")
        params = {
            "objectIds": oid,
            "outFields": "ROUTE_PRMRY_NM",
            "returnGeometry": "true",
            "outSR": "4326",
            "f": "json",
        }
        client = get_async_client()  # shared keep-alive client
        resp = await client.get(_BLM_QUERY_URL, params=params)
        resp.raise_for_status()
        feats = resp.json().get("features") or []
        if not feats:
            raise ValueError(f"BLM route {item_id} not found.")
        attrs = feats[0].get("attributes") or {}
        paths = (feats[0].get("geometry") or {}).get("paths") or []
        name = str(attrs.get("ROUTE_PRMRY_NM") or fallback_name).strip()
        return _paths_to_gpx(name, paths, "FindTrails (BLM Public Lands)"), f"{name}.gpx"
