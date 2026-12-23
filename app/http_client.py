from __future__ import annotations

import asyncio
import time
from collections import OrderedDict
from typing import Any

import httpx

USER_AGENT = "FindTrails/1.0 (+open-source-local-gpx)"

_ASYNC_CLIENT: httpx.AsyncClient | None = None
_SYNC_CLIENT: httpx.Client | None = None

# Small in-memory TTL cache for expensive shared OSM bbox fetches (e.g. Explore + Camp/Water)
_OSM_BBOX_CACHE: OrderedDict[str, tuple[float, list[dict[str, Any]]]] = OrderedDict()
_OSM_BBOX_TTL_SEC = 60.0
_OSM_BBOX_MAX_ITEMS = 12

_OVERPASS_URLS = (
    "https://overpass-api.de/api/interpreter",
    "https://overpass.kumi.systems/api/interpreter",
)


async def _post_overpass(query: str) -> list[dict[str, Any]]:
    client = get_async_client()
    last_exc: Exception | None = None
    for idx, url in enumerate(_OVERPASS_URLS):
        try:
            resp = await client.post(url, data={"data": query}, timeout=16.0)
            if resp.status_code in (429, 503, 504) and idx + 1 < len(_OVERPASS_URLS):
                last_exc = httpx.HTTPStatusError(
                    f"Overpass HTTP {resp.status_code}", request=resp.request, response=resp
                )
                continue
            resp.raise_for_status()
            return resp.json().get("elements") or []
        except httpx.HTTPStatusError as exc:
            last_exc = exc
            if exc.response.status_code in (429, 403, 503, 504) and idx + 1 < len(_OVERPASS_URLS):
                continue
            raise
        except Exception as exc:
            last_exc = exc
            if idx + 1 < len(_OVERPASS_URLS):
                continue
            raise
    if last_exc:
        raise last_exc
    return []


async def fetch_overpass_trail_elements(
    south: float, north: float, west: float, east: float
) -> list[dict[str, Any]]:
    """
    Fetch only named trail/piste ways + skeleton nodes from Overpass API.
    Avoids downloading buildings/roads in dense urban-adjacent areas (20x+ faster than /map.json).
    """
    q = (
        f"[out:json][timeout:14];\n"
        f"(\n"
        f'  way["highway"~"^(path|footway|track|bridleway|cycleway|steps)$"]["name"]({south:.5f},{west:.5f},{north:.5f},{east:.5f});\n'
        f'  way["piste:type"]["name"]({south:.5f},{west:.5f},{north:.5f},{east:.5f});\n'
        f");\n"
        f"out body;\n"
        f">;\n"
        f"out skel qt;"
    )
    return await _post_overpass(q)


async def fetch_overpass_poi_elements(
    south: float, north: float, west: float, east: float
) -> list[dict[str, Any]]:
    """Fetch only camp & water POIs (no buildings/roads) from Overpass API."""
    bb = f"{south:.5f},{west:.5f},{north:.5f},{east:.5f}"
    q = (
        f"[out:json][timeout:14];\n"
        f"(\n"
        f'  nwr["tourism"~"^(camp_site|camp_pitch)$"]({bb});\n'
        f'  nwr["backcountry"="yes"]({bb});\n'
        f'  nwr["natural"~"^(spring|waterfall)$"]({bb});\n'
        f'  nwr["amenity"="drinking_water"]({bb});\n'
        f'  nwr["man_made"="water_well"]({bb});\n'
        f");\n"
        f"out body;\n"
        f">;\n"
        f"out skel qt;"
    )
    return await _post_overpass(q)


async def fetch_osm_bbox_elements(
    south: float, north: float, west: float, east: float
) -> list[dict[str, Any]]:
    """Fetch OSM v0.6 map elements for a bbox with 60s in-memory deduplication."""
    lat_span = abs(north - south)
    lon_span = abs(east - west)
    if lat_span * lon_span > 0.22:
        mid_lat = (south + north) / 2.0
        mid_lon = (west + east) / 2.0
        half = 0.21
        south, north = mid_lat - half, mid_lat + half
        west, east = mid_lon - half, mid_lon + half

    key = f"{west:.3f},{south:.3f},{east:.3f},{north:.3f}"
    now = time.monotonic()
    cached = _OSM_BBOX_CACHE.get(key)
    if cached and (now - cached[0]) < _OSM_BBOX_TTL_SEC:
        _OSM_BBOX_CACHE.move_to_end(key)
        return cached[1]

    client = get_async_client()
    resp = await client.get(
        "https://api.openstreetmap.org/api/0.6/map.json",
        params={"bbox": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}"},
        timeout=25.0,
    )
    if resp.status_code == 429:
        retry_after = float(resp.headers.get("Retry-After") or "1.5")
        await asyncio.sleep(min(max(retry_after, 0.5), 5.0))
        resp = await client.get(
            "https://api.openstreetmap.org/api/0.6/map.json",
            params={"bbox": f"{west:.5f},{south:.5f},{east:.5f},{north:.5f}"},
            timeout=25.0,
        )
    resp.raise_for_status()
    elements = resp.json().get("elements") or []

    _OSM_BBOX_CACHE[key] = (now, elements)
    _OSM_BBOX_CACHE.move_to_end(key)
    while len(_OSM_BBOX_CACHE) > _OSM_BBOX_MAX_ITEMS:
        _OSM_BBOX_CACHE.popitem(last=False)
    return elements


def get_async_client() -> httpx.AsyncClient:
    """Shared keep-alive AsyncClient so repeat API/GIS calls reuse TLS connections."""
    global _ASYNC_CLIENT
    if _ASYNC_CLIENT is None or _ASYNC_CLIENT.is_closed:
        _ASYNC_CLIENT = httpx.AsyncClient(
            headers={"User-Agent": USER_AGENT},
            timeout=25.0,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=24, max_keepalive_connections=12),
        )
    return _ASYNC_CLIENT


def get_sync_client() -> httpx.Client:
    """Shared keep-alive sync Client for worker-thread tasks (e.g. DEM elevation)."""
    global _SYNC_CLIENT
    if _SYNC_CLIENT is None or _SYNC_CLIENT.is_closed:
        _SYNC_CLIENT = httpx.Client(
            headers={"User-Agent": USER_AGENT},
            timeout=15.0,
            follow_redirects=True,
            limits=httpx.Limits(max_connections=12, max_keepalive_connections=6),
        )
    return _SYNC_CLIENT


async def close_http_clients() -> None:
    global _ASYNC_CLIENT, _SYNC_CLIENT
    if _ASYNC_CLIENT is not None and not _ASYNC_CLIENT.is_closed:
        await _ASYNC_CLIENT.aclose()
        _ASYNC_CLIENT = None
    if _SYNC_CLIENT is not None and not _SYNC_CLIENT.is_closed:
        _SYNC_CLIENT.close()
        _SYNC_CLIENT = None
