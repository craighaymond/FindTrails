from __future__ import annotations

import asyncio
from typing import Any

from app.http_client import get_async_client

_BLM_CAMP_URL = (
    "https://gis.blm.gov/arcgis/rest/services/recreation/"
    "BLM_Natl_Recreation_Sites_Facilities/MapServer/2/query"
)

MAX_POI_SPAN_DEG = 0.25


async def _scan_osm_pois(
    south: float, north: float, west: float, east: float
) -> list[dict[str, Any]]:
    client = get_async_client()
    lat_span = abs(north - south)
    lon_span = abs(east - west)
    if lat_span * lon_span > 0.22:
        mid_lat = (south + north) / 2.0
        mid_lon = (west + east) / 2.0
        half = 0.21
        south, north = mid_lat - half, mid_lat + half
        west, east = mid_lon - half, mid_lon + half

    resp = await client.get(
        "https://api.openstreetmap.org/api/0.6/map.json",
        params={"bbox": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}"},
        timeout=20.0,
    )
    resp.raise_for_status()
    elements = resp.json().get("elements") or []

    nodes = {
        int(el["id"]): (float(el["lat"]), float(el["lon"]))
        for el in elements
        if el.get("type") == "node" and "lat" in el and "lon" in el
    }

    features: list[dict[str, Any]] = []
    seen_coords: set[tuple[str, float, float]] = set()

    for el in elements:
        tags = el.get("tags") or {}
        if not tags:
            continue

        tourism = tags.get("tourism", "")
        natural = tags.get("natural", "")
        amenity = tags.get("amenity", "")
        man_made = tags.get("man_made", "")

        kind = None
        subtype = ""
        is_free = False
        notes_parts: list[str] = []

        if tourism in ("camp_site", "camp_pitch") or tags.get("backcountry") == "yes":
            kind = "camp"
            if tags.get("fee") == "no" or tags.get("backcountry") == "yes":
                is_free = True
                subtype = "Free / Dispersed Campsite"
            elif tags.get("fee") == "yes":
                subtype = "Campground (Fee)"
            else:
                subtype = "Campsite"
            if tags.get("tents") == "yes":
                notes_parts.append("Tents OK")
            if tags.get("drinking_water") == "yes":
                notes_parts.append("Drinking water")
            if tags.get("toilets") == "yes":
                notes_parts.append("Toilets")
        elif natural in ("spring", "waterfall") or amenity == "drinking_water" or man_made == "water_well":
            kind = "water"
            if amenity == "drinking_water":
                is_free = True
                subtype = "Drinking Water (Potable)"
            elif natural == "spring":
                is_free = True
                subtype = "Natural Spring (Filter)"
            elif natural == "waterfall":
                is_free = True
                subtype = "Waterfall / Seasonal Water"
            else:
                is_free = True
                subtype = "Water Well (Filter)"
            if tags.get("intermittent") == "yes" or tags.get("seasonal") == "yes":
                notes_parts.append("Seasonal / Intermittent")

        if not kind:
            continue

        # Resolve coordinates (node directly, or centroid of way)
        lat = lon = None
        if el.get("type") == "node" and "lat" in el and "lon" in el:
            lat, lon = float(el["lat"]), float(el["lon"])
        elif el.get("type") == "way":
            pts = [nodes[nid] for nid in (el.get("nodes") or []) if nid in nodes]
            if pts:
                lat = sum(p[0] for p in pts) / len(pts)
                lon = sum(p[1] for p in pts) / len(pts)

        if lat is None or lon is None:
            continue

        dedup_key = (kind, round(lat, 4), round(lon, 4))
        if dedup_key in seen_coords:
            continue
        seen_coords.add(dedup_key)

        name = (tags.get("name") or subtype).strip()
        if tags.get("description"):
            notes_parts.append(str(tags["description"])[:120])

        features.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(lon, 6), round(lat, 6)]},
                "properties": {
                    "kind": kind,
                    "icon": "⛺" if kind == "camp" else "💧",
                    "name": name,
                    "subtype": subtype,
                    "is_free": is_free,
                    "source": "OpenStreetMap",
                    "notes": " • ".join(notes_parts),
                    "lat": round(lat, 5),
                    "lon": round(lon, 5),
                },
            }
        )

    return features


async def _scan_blm_campgrounds(
    south: float, north: float, west: float, east: float
) -> list[dict[str, Any]]:
    client = get_async_client()
    params = {
        "where": "1=1",
        "geometry": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}",
        "geometryType": "esriGeometryEnvelope",
        "inSR": "4326",
        "spatialRel": "esriSpatialRelIntersects",
        "outFields": "*",
        "returnGeometry": "true",
        "outSR": "4326",
        "resultRecordCount": "100",
        "f": "json",
    }
    resp = await client.get(_BLM_CAMP_URL, params=params, timeout=15.0)
    if resp.status_code != 200:
        return []
    feats = resp.json().get("features") or []
    out: list[dict[str, Any]] = []
    for f in feats:
        attrs = f.get("attributes") or {}
        geom = f.get("geometry") or {}
        lon, lat = geom.get("x"), geom.get("y")
        if lon is None or lat is None:
            continue
        name = (
            attrs.get("FET_NAME")
            or attrs.get("REC_AREA_NAME")
            or attrs.get("NAME")
            or "BLM Campground"
        )
        out.append(
            {
                "type": "Feature",
                "geometry": {"type": "Point", "coordinates": [round(float(lon), 6), round(float(lat), 6)]},
                "properties": {
                    "kind": "camp",
                    "icon": "⛺",
                    "name": str(name).strip(),
                    "subtype": "BLM Public Lands Camping",
                    "is_free": True,
                    "source": "BLM Recreation",
                    "notes": "Public BLM recreation site",
                    "lat": round(float(lat), 5),
                    "lon": round(float(lon), 5),
                },
            }
        )
    return out


async def fetch_pois_in_bbox(
    south: float, north: float, west: float, east: float
) -> dict[str, Any]:
    if abs(north - south) > MAX_POI_SPAN_DEG or abs(east - west) > MAX_POI_SPAN_DEG:
        return {
            "too_wide": True,
            "count": 0,
            "camp_count": 0,
            "water_count": 0,
            "geojson": {"type": "FeatureCollection", "features": []},
        }

    osm_res, blm_res = await asyncio.gather(
        _scan_osm_pois(south, north, west, east),
        _scan_blm_campgrounds(south, north, west, east),
        return_exceptions=True,
    )

    features: list[dict[str, Any]] = []
    if isinstance(osm_res, list):
        features.extend(osm_res)
    if isinstance(blm_res, list):
        features.extend(blm_res)

    camp_count = sum(1 for f in features if f["properties"]["kind"] == "camp")
    water_count = sum(1 for f in features if f["properties"]["kind"] == "water")

    return {
        "too_wide": False,
        "count": len(features),
        "camp_count": camp_count,
        "water_count": water_count,
        "geojson": {"type": "FeatureCollection", "features": features},
    }
