from __future__ import annotations

import json
import os
import subprocess
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

from fastapi import FastAPI, File, Form, HTTPException, Query, Request, UploadFile
from fastapi.responses import FileResponse, JSONResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field, field_validator

from app.bounded_cache import BoundedTTLCache
from app.config import AppSettings, BUNDLE_ROOT, DATA_DIR, IS_FROZEN, load_settings, save_settings
from app.database import (
    count_trails,
    get_existing_source_ids,
    get_library_summary,
    get_trail_by_id,
    init_db,
    list_trails,
    update_trail_meta,
)
from app.devices import (
    copy_gpx_to_device,
    detect_usb_gps_devices,
    device_trail_identities,
    device_trail_identity,
    fit_bytes_to_gpx,
    read_device_file_bytes,
    scan_device_trails,
)
from app.devices import trail_identity_key as _trail_identity_key
from app.downloader import download_manager
from app.geocoder import warm_up_geocoder
from app.geometry import simplify_geojson, tolerance_for_zoom
from app.gpx_health import autofix_trail_gpx, gpx_health_checker
from app.http_client import close_http_clients
from app.http_gzip import ConditionalGZipMiddleware
from app.organizer import (
    DeleteTrailError,
    delete_trail,
    enrich_library_trails,
    ingest_gpx_bytes,
    scan_library_folder,
)
from app.security import (
    TOKEN_COOKIE,
    host_is_allowed,
    merge_settings_update,
    origin_is_same_site,
    public_settings,
    token_matches,
)
from app.url_safety import (
    MAX_UPLOAD_FILES,
    MAX_UPLOAD_FILE_BYTES,
    MAX_UPLOAD_TOTAL_BYTES,
    ResponseTooLargeError,
    UnsafeUrlError,
    fetch_public_url_capped,
    validate_public_url,
)
from app.sources import get_source, list_sources
from app.threading_pool import MAX_WORKERS, get_worker_pool, shutdown_worker_pool
from app.tile_cache import TILE_SOURCES, tile_cache, validate_tile_coords
from app.updater import apply_update, check_for_update
from app.version import APP_VERSION
from app.watcher import downloads_watcher

STATIC_DIR = (BUNDLE_ROOT / "app" / "static") if IS_FROZEN else (Path(__file__).resolve().parent / "static")


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    settings = load_settings()
    downloads_watcher.sync_with_settings(settings)
    # Warm up the offline reverse-geocoder KD-Tree in background so first user search is instant
    get_worker_pool().submit(warm_up_geocoder)
    # Start low-priority GPX health checker (runs after 6s idle, only checks new/changed files)
    gpx_health_checker.start(initial_delay_sec=6.0)
    yield
    gpx_health_checker.stop()
    downloads_watcher.stop()
    await close_http_clients()
    shutdown_worker_pool()


app = FastAPI(title="FindTrails", version="1.0.0", lifespan=lifespan)

# Gzip is OFF by default (localhost bytes are free; compression is CPU).
# The flag is cached in memory and refreshed on settings save — never a
# settings-file read per request. LAN users (--host 0.0.0.0) can opt in
# via Settings; level 1, images/PBFs/streams excluded (app.http_gzip).
_gzip_enabled_cache: bool | None = None


def _gzip_is_enabled() -> bool:
    global _gzip_enabled_cache
    if _gzip_enabled_cache is None:
        try:
            _gzip_enabled_cache = bool(load_settings().gzip_enabled)
        except Exception:
            _gzip_enabled_cache = False
    return _gzip_enabled_cache


def _set_gzip_enabled(value: bool) -> None:
    global _gzip_enabled_cache
    _gzip_enabled_cache = bool(value)


app.add_middleware(
    ConditionalGZipMiddleware,
    enabled_getter=_gzip_is_enabled,
    minimum_size=1024,
    compresslevel=1,
)
app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")


class EnqueueItem(BaseModel):
    source: str
    source_id: str
    name: str
    url: str = ""


class EnqueueRequest(BaseModel):
    items: list[EnqueueItem]


class SendToDeviceRequest(BaseModel):
    target_dir: str | None = None


class DeviceImportRequest(BaseModel):
    file_paths: list[str]
    device_name: str = "Garmin Device"


class StravaImportItem(BaseModel):
    kind: str
    strava_id: str
    name: str


class StravaImportRequest(BaseModel):
    items: list[StravaImportItem]


class ImportUrlRequest(BaseModel):
    url: str
    allow_spatial_duplicate: bool = False


class TrailMetaRequest(BaseModel):
    user_rating: int | None = None
    notes: str | None = None


class EditPoint(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    ele: float | None = None
    time: str | None = None

    @field_validator("lat", "lon", "ele", mode="after")
    @classmethod
    def _finite(cls, v: float | None) -> float | None:
        import math

        if v is not None and not math.isfinite(v):
            raise ValueError("coordinate/elevation must be a finite number")
        return v


class EditWaypoint(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    name: str = "Waypoint"
    sym: str = ""


# Save-edit payload caps: generous for real trails, bounded against abuse.
MAX_EDIT_SEGMENTS = 200
MAX_EDIT_POINTS_PER_SEGMENT = 50_000
MAX_EDIT_TOTAL_POINTS = 200_000
MAX_EDIT_WAYPOINTS = 1_000


class SaveEditedTrailRequest(BaseModel):
    new_name: str
    segments: list[list[EditPoint]]
    segment_origins: list[str] = []
    waypoints: list[EditWaypoint] = []
    enrich_elevation: bool = True


# Paths reachable without the API token. The index/static shell contains no
# secrets; /api/health is liveness-only for the launcher; the Strava callback
# is protected by a one-time OAuth state nonce; bootstrap exchanges the
# launch-URL token for the session cookie.
_PUBLIC_PATHS = {"/", "/favicon.ico", "/api/health", "/api/auth/bootstrap", "/api/strava/callback"}
_STATE_CHANGING = {"POST", "PUT", "PATCH", "DELETE"}


@app.middleware("http")
async def _api_trust_boundary(request, call_next):
    path = request.url.path
    host = request.headers.get("host")
    if not host_is_allowed(host):
        return JSONResponse(
            status_code=400,
            content={"detail": "Unrecognized Host header. Open FindTrails via its local address."},
        )
    if request.method in _STATE_CHANGING:
        if request.headers.get("sec-fetch-site", "").lower() == "cross-site":
            return JSONResponse(status_code=403, content={"detail": "Cross-site request rejected."})
        if not origin_is_same_site(
            request.headers.get("origin"), request.headers.get("referer"), host
        ):
            return JSONResponse(status_code=403, content={"detail": "Cross-origin request rejected."})
    if path.startswith("/api/") and path not in _PUBLIC_PATHS:
        auth = request.headers.get("authorization", "")
        candidate = (
            auth[7:].strip()
            if auth.lower().startswith("bearer ")
            else request.headers.get("x-findtrails-token")
            or request.cookies.get(TOKEN_COOKIE)
        )
        if not token_matches(candidate):
            return JSONResponse(
                status_code=401,
                content={
                    "detail": "Unauthorized. Relaunch FindTrails (or reopen it from the "
                    "launcher) so this browser gets a fresh access token."
                },
            )
    response = await call_next(request)
    if path == "/" or path.startswith("/static/"):
        # no-cache = revalidate every load; StaticFiles/FileResponse ETags
        # turn unchanged assets into tiny 304s instead of full refetches,
        # while app updates are still picked up immediately.
        response.headers["Cache-Control"] = "no-cache"
    return response


@app.post("/api/auth/bootstrap")
async def api_auth_bootstrap(request: Request) -> Response:
    """Exchange the launch-URL token for an HttpOnly session cookie."""
    try:
        payload = await request.json()
    except Exception:
        payload = {}
    candidate = str((payload or {}).get("token") or "") or request.headers.get(
        "x-findtrails-token", ""
    )
    if not token_matches(candidate):
        return JSONResponse(status_code=401, content={"detail": "Invalid access token."})
    response = JSONResponse(content={"ok": True})
    response.set_cookie(
        TOKEN_COOKIE,
        candidate.strip(),
        httponly=True,
        samesite="lax",
        path="/",
        max_age=60 * 60 * 24 * 365,
    )
    return response


@app.get("/")
def serve_index() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "index.html"))


@app.get("/favicon.ico")
def serve_favicon() -> FileResponse:
    return FileResponse(str(STATIC_DIR / "favicon.svg"), media_type="image/svg+xml")


@app.get("/api/health")
async def api_health() -> dict[str, str]:
    return {"app": "findtrails", "status": "ok", "version": APP_VERSION}


@app.get("/api/health/gpx")
def api_gpx_health_status() -> dict[str, Any]:
    return gpx_health_checker.get_status()


@app.post("/api/health/gpx/scan")
def api_gpx_health_scan(force_all: bool = Query(default=False)) -> dict[str, Any]:
    gpx_health_checker.schedule_check(delay_sec=0.2, force_all=force_all)
    return {"status": "scheduled", "force_all": force_all}


@app.post("/api/health/gpx/{trail_id}/autofix")
async def api_gpx_health_autofix(trail_id: int) -> dict[str, Any]:
    import asyncio

    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(get_worker_pool(), autofix_trail_gpx, trail_id)
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Auto-fix failed: {exc}")


@app.post("/api/health/gpx/{trail_id}/dismiss")
def api_gpx_health_dismiss(trail_id: int) -> dict[str, Any]:
    from app.database import dismiss_gpx_health

    return {"dismissed": dismiss_gpx_health(trail_id)}


@app.get("/api/update/check")
async def api_update_check(force: bool = Query(default=False)) -> dict[str, Any]:
    return await check_for_update(force=force)


@app.post("/api/update/apply")
async def api_update_apply() -> dict[str, Any]:
    return await apply_update()


@app.get("/api/satellite-date")
async def api_satellite_date(
    lat: float = Query(...),
    lon: float = Query(...),
    zoom: float = Query(default=13.0),
) -> dict[str, Any]:
    from app.http_client import get_async_client

    span = max(0.005, 0.25 / (2 ** max(0.0, zoom - 10.0)))
    extent = f"{lon - span:.5f},{lat - span:.5f},{lon + span:.5f},{lat + span:.5f}"
    try:
        client = get_async_client()
        resp = await client.get(
            "https://server.arcgisonline.com/ArcGIS/rest/services/World_Imagery/MapServer/identify",
            params={
                "geometry": f"{lon:.5f},{lat:.5f}",
                "geometryType": "esriGeometryPoint",
                "sr": "4326",
                "layers": "all",
                "tolerance": "1",
                "mapExtent": extent,
                "imageDisplay": "800,600,96",
                "returnGeometry": "false",
                "f": "json",
            },
            timeout=8.0,
        )
        if resp.status_code != 200:
            return {"date": None}
        results = resp.json().get("results") or []
    except Exception:
        return {"date": None}

    best_attrs = None
    z_int = round(zoom)
    for r in results:
        attrs = r.get("attributes") or {}
        d_raw = str(attrs.get("DATE (YYYYMMDD)") or "").strip()
        if not d_raw or len(d_raw) < 8:
            continue
        try:
            min_z = int(attrs.get("MinMapLevel") or 0)
            max_z = int(attrs.get("MaxMapLevel") or 24)
        except Exception:
            min_z, max_z = 0, 24
        if min_z <= z_int <= max_z:
            best_attrs = attrs
            break
        if best_attrs is None:
            best_attrs = attrs

    if not best_attrs:
        return {"date": None}

    d_raw = str(best_attrs.get("DATE (YYYYMMDD)") or "").strip()
    fmt_date = f"{d_raw[:4]}-{d_raw[4:6]}-{d_raw[6:8]}" if len(d_raw) >= 8 else str(best_attrs.get("SRC_DATE2") or "")
    res_m = str(best_attrs.get("RESOLUTION (M)") or "").strip()
    src_info = str(best_attrs.get("SOURCE_INFO") or best_attrs.get("SOURCE") or "").strip()
    return {
        "date": fmt_date or None,
        "resolution_m": res_m or None,
        "source": src_info or None,
    }


_LAYER_DATE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=256, ttl_seconds=None)


@app.get("/api/layer-date")
async def api_layer_date(
    layer: str = Query(...),
    lat: float = Query(default=39.5),
    lon: float = Query(default=-98.5),
    zoom: float = Query(default=12.0),
) -> dict[str, Any]:
    import math
    import re
    import time
    from email.utils import parsedate_to_datetime
    from app.http_client import get_async_client

    now = time.monotonic()
    client = get_async_client()

    if layer == "public_lands":
        key = ("public_lands",)
        cached = _LAYER_DATE_CACHE.get(key)
        if cached and (now - cached[0]) < 86400.0:
            return cached[1]
        out: dict[str, Any] = {"layer": "public_lands", "date": None, "source": "BLM SMA"}
        try:
            r = await client.get(
                "https://gis.blm.gov/arcgis/rest/services/lands/BLM_Natl_SMA_Cached_with_PriUnk/MapServer?f=pjson",
                timeout=6.0,
            )
            if r.status_code == 200:
                meta = r.json()
                blob = " ".join(
                    str(meta.get(k) or "") for k in ("description", "serviceDescription", "copyrightText")
                ) + " " + str(meta.get("documentInfo") or "")
                m = re.search(r"\b(20\d{2}[-/]\d{2}[-/]\d{2}|(?:Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)[a-z]*\s+\d{1,2},?\s+20\d{2}|20\d{2})\b", blob, re.I)
                if m:
                    out["date"] = m.group(1)
                elif r.headers.get("last-modified"):
                    dt = parsedate_to_datetime(r.headers["last-modified"])
                    out["date"] = dt.strftime("%Y-%m-%d")
        except Exception:
            pass
        _LAYER_DATE_CACHE[key] = (now, out)
        return out

    if layer in ("topo", "osm"):
        z = max(1, min(15 if layer == "topo" else 17, int(round(zoom))))
        lat_c = max(-85.0, min(85.0, lat))
        n = 2**z
        x = int((lon + 180.0) / 360.0 * n) % n
        lat_rad = math.radians(lat_c)
        y = int((1.0 - math.log(math.tan(lat_rad) + 1.0 / math.cos(lat_rad)) / math.pi) / 2.0 * n)
        y = max(0, min(n - 1, y))

        key = (layer, z, x, y)
        cached = _LAYER_DATE_CACHE.get(key)
        if cached and (now - cached[0]) < 600.0:
            return cached[1]

        url = (
            f"https://tile.opentopomap.org/{z}/{x}/{y}.png"
            if layer == "topo"
            else f"https://tile.openstreetmap.org/{z}/{x}/{y}.png"
        )
        src_name = "OpenTopoMap / OSM" if layer == "topo" else "OpenStreetMap"
        out = {"layer": layer, "date": None, "source": src_name}
        try:
            r = await client.head(url, timeout=4.0)
            lm = r.headers.get("last-modified")
            if lm:
                dt = parsedate_to_datetime(lm)
                out["date"] = dt.strftime("%Y-%m-%d")
        except Exception:
            pass
        _LAYER_DATE_CACHE[key] = (now, out)
        return out

    return {"layer": layer, "date": None, "source": ""}


_WMO_WEATHER = {
    0: ("☀️", "Clear"),
    1: ("🌤", "Mostly Clear"),
    2: ("⛅", "Partly Cloudy"),
    3: ("☁️", "Overcast"),
    45: ("🌫", "Fog"),
    48: ("🌫", "Rime Fog"),
    51: ("🌦", "Light Drizzle"),
    53: ("🌦", "Drizzle"),
    55: ("🌧", "Heavy Drizzle"),
    61: ("🌧", "Light Rain"),
    63: ("🌧", "Rain"),
    65: ("🌧", "Heavy Rain"),
    71: ("🌨", "Light Snow"),
    73: ("❄️", "Snow"),
    75: ("❄️", "Heavy Snow"),
    77: ("❄️", "Snow Grains"),
    80: ("🌦", "Rain Showers"),
    81: ("🌧", "Showers"),
    82: ("⛈", "Heavy Showers"),
    85: ("🌨", "Snow Showers"),
    86: ("❄️", "Heavy Snow Showers"),
    95: ("⛈", "Thunderstorm"),
    96: ("⛈", "T-Storm w/ Hail"),
    99: ("⛈", "Severe T-Storm"),
}


_RADAR_CACHE: tuple[float, dict[str, Any] | None] = (0.0, None)
_FORECAST_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=128, ttl_seconds=None)


@app.get("/api/weather")
async def api_weather(lat: float = Query(...), lon: float = Query(...)) -> dict[str, Any]:
    import asyncio
    import time
    from datetime import datetime, timezone
    from app.http_client import get_async_client

    client = get_async_client()
    now = time.monotonic()

    async def _fetch_radar():
        global _RADAR_CACHE
        if _RADAR_CACHE[1] is not None and (now - _RADAR_CACHE[0]) < 300.0:
            return _RADAR_CACHE[1]
        try:
            r = await client.get("https://api.rainviewer.com/public/weather-maps.json", timeout=8.0)
            if r.status_code != 200:
                return _RADAR_CACHE[1]
            j = r.json()
            host = j.get("host") or "https://tilecache.rainviewer.com"
            past = (j.get("radar") or {}).get("past") or []
            if not past:
                return None
            latest = past[-1]
            ts = int(latest.get("time") or 0)
            path = latest.get("path") or ""
            tile_url = f"{host}{path}/256/{{z}}/{{x}}/{{y}}/2/1_1.png"
            ts_str = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%H:%M UTC") if ts else ""
            val = {"tile_url": tile_url, "time_utc": ts_str, "timestamp": ts}
            _RADAR_CACHE = (now, val)
            return val
        except Exception:
            return _RADAR_CACHE[1]

    async def _fetch_forecast():
        grid_key = (round(lat, 2), round(lon, 2))
        cached = _FORECAST_CACHE.get(grid_key)
        if cached and (now - cached[0]) < 600.0:
            return cached[1]
        try:
            r = await client.get(
                "https://api.open-meteo.com/v1/forecast",
                params={
                    "latitude": f"{lat:.4f}",
                    "longitude": f"{lon:.4f}",
                    "current": "temperature_2m,wind_speed_10m,weather_code",
                    "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_probability_max",
                    "temperature_unit": "fahrenheit",
                    "wind_speed_unit": "mph",
                    "forecast_days": 3,
                    "timezone": "auto",
                },
                timeout=8.0,
            )
            if r.status_code != 200:
                return None
            val = r.json()
            _FORECAST_CACHE[grid_key] = (now, val)
            return val
        except Exception:
            return None

    radar, fc = await asyncio.gather(_fetch_radar(), _fetch_forecast())

    current_out = None
    daily_out = []
    if fc:
        cur = fc.get("current") or {}
        if "temperature_2m" in cur:
            tf = float(cur["temperature_2m"])
            tc = (tf - 32.0) * 5.0 / 9.0
            w_mph = float(cur.get("wind_speed_10m") or 0.0)
            code = int(cur.get("weather_code") or 0)
            icon, label = _WMO_WEATHER.get(code, ("🌡", "Weather"))
            current_out = {
                "temp_f": round(tf),
                "temp_c": round(tc),
                "wind_mph": round(w_mph),
                "wind_kph": round(w_mph * 1.60934),
                "icon": icon,
                "label": label,
            }
        daily = fc.get("daily") or {}
        dates = daily.get("time") or []
        maxs = daily.get("temperature_2m_max") or []
        mins = daily.get("temperature_2m_min") or []
        precips = daily.get("precipitation_probability_max") or []
        codes = daily.get("weather_code") or []
        for i in range(min(3, len(dates))):
            code = int(codes[i]) if i < len(codes) and codes[i] is not None else 0
            icon, _ = _WMO_WEATHER.get(code, ("🌡", ""))
            daily_out.append(
                {
                    "date": dates[i],
                    "icon": icon,
                    "max_f": round(float(maxs[i])) if i < len(maxs) and maxs[i] is not None else None,
                    "min_f": round(float(mins[i])) if i < len(mins) and mins[i] is not None else None,
                    "max_c": round((float(maxs[i]) - 32.0) * 5.0 / 9.0) if i < len(maxs) and maxs[i] is not None else None,
                    "min_c": round((float(mins[i]) - 32.0) * 5.0 / 9.0) if i < len(mins) and mins[i] is not None else None,
                    "precip_pct": int(precips[i]) if i < len(precips) and precips[i] is not None else 0,
                }
            )

    return {"radar": radar, "current": current_out, "daily": daily_out}


@app.get("/api/pois/bbox")
async def api_pois_bbox(
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
) -> dict[str, Any]:
    from app.pois import fetch_pois_in_bbox

    return await fetch_pois_in_bbox(south, north, west, east)


@app.post("/api/shutdown")
def api_shutdown() -> dict[str, str]:
    import signal
    import threading
    import time
    from app.config import DATA_DIR

    def _stop_soon() -> None:
        time.sleep(0.35)
        downloads_watcher.stop()
        runtime_file = DATA_DIR / "runtime.json"
        try:
            if runtime_file.exists():
                runtime_file.unlink()
        except Exception:
            pass
        os.kill(os.getpid(), signal.SIGTERM)

    threading.Thread(target=_stop_soon, daemon=True).start()
    return {"status": "shutting_down"}


@app.get("/api/summary")
def api_summary() -> dict[str, Any]:
    summary = get_library_summary()
    summary["watcher"] = downloads_watcher.get_status()
    summary["settings"] = public_settings(load_settings())
    return summary


@app.get("/api/trails")
def api_list_trails(
    q: str | None = Query(default=None),
    country: str | None = Query(default=None),
    state: str | None = Query(default=None),
    source: str | None = Query(default=None),
) -> dict[str, Any]:
    trails = list_trails(q=q, country=country, state=state, source=source, include_geojson=False)
    return {"count": len(trails), "trails": trails}


# Pre-serialized bytes: a dict cache still paid full json.dumps on every
# hit (~1.7s at 5k trails / z15 before this batch). Fingerprint in the key
# means ingest/delete/edit invalidates by construction.
_GEOJSON_RESPONSE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=16, ttl_seconds=300.0)
# Viewport geometry cap: nearest-to-center trails win, truncation disclosed
# in meta (never a silent alphabetical slice).
LIBRARY_GEO_VIEWPORT_CAP = 1000
# Full geometry is only ever served viewport-scoped. Without a bbox, zoom
# is capped at z10 tolerance (the overview bucket; finer unscoped
# simplification of a 5k library costs seconds of DP for no viewer) so no request can pull whole-library full
# geometry (46 MB at 5k trails before this batch).
LIBRARY_GEO_UNSCOPED_MAX_ZOOM = 10.0


@app.get("/api/trails/geojson")
def api_trails_geojson(
    q: str | None = Query(default=None),
    country: str | None = Query(default=None),
    state: str | None = Query(default=None),
    source: str | None = Query(default=None),
    south: float | None = Query(default=None),
    north: float | None = Query(default=None),
    west: float | None = Query(default=None),
    east: float | None = Query(default=None),
    zoom: float | None = Query(default=None),
) -> Response:
    """Library map geometry as pre-serialized JSON bytes.

    Bbox scopes to the viewport in SQL; zoom simplifies to ~1.5px.
    Full geometry (zoom >= 14) requires a bbox and is capped at the
    nearest LIBRARY_GEO_VIEWPORT_CAP trails with meta disclosure.
    Full single-trail geometry remains at /api/trails/{id}."""
    bbox = None
    if south is not None and north is not None and west is not None and east is not None:
        bbox = (south, north, west, east)
    effective_zoom = zoom
    if bbox is None and zoom is not None:
        effective_zoom = min(float(zoom), LIBRARY_GEO_UNSCOPED_MAX_ZOOM)
    fingerprint = get_library_summary().get("library_fingerprint", "")
    cache_key = (
        fingerprint, q, country, state, source,
        tuple(round(v, 5) for v in bbox) if bbox else None,
        round(effective_zoom, 2) if effective_zoom is not None else None,
    )
    cached = _GEOJSON_RESPONSE_CACHE.get(cache_key)
    if cached is not None:
        return Response(content=cached, media_type="application/json")
    total = count_trails(q=q, country=country, state=state, source=source, bbox=bbox)
    cap = LIBRARY_GEO_VIEWPORT_CAP if bbox is not None else None
    center = None
    if bbox is not None and total > cap:
        center = ((bbox[0] + bbox[1]) / 2.0, (bbox[2] + bbox[3]) / 2.0)
    trails = list_trails(
        q=q, country=country, state=state, source=source,
        include_geojson=True, bbox=bbox, limit=cap, order_center=center,
    )
    tolerance = tolerance_for_zoom(effective_zoom)
    point_features: list[dict[str, Any]] = []
    line_features: list[dict[str, Any]] = []
    for t in trails:
        props = {
            "id": t["id"], "name": t["name"], "country": t["country"],
            "state": t["state"], "source": t["source"],
            "distance_km": t["distance_km"],
            "elevation_gain_m": t["elevation_gain_m"],
            "route_type": t.get("route_type") or "One-Way",
            "difficulty": t.get("difficulty") or "",
            "activities": t.get("activities") or [],
            "gpx_date": t.get("gpx_date") or "",
            "user_rating": t.get("user_rating"),
            "filename": t["filename"], "file_path": t["file_path"],
            "min_lat": t["min_lat"], "max_lat": t["max_lat"],
            "min_lon": t["min_lon"], "max_lon": t["max_lon"],
            "start_lat": t["start_lat"], "start_lon": t["start_lon"],
        }
        point_features.append({
            "type": "Feature", "id": t["id"],
            "geometry": {"type": "Point",
                         "coordinates": [t["center_lon"], t["center_lat"]]},
            "properties": props,
        })
        line_features.append({
            "type": "Feature", "id": t["id"],
            "geometry": simplify_geojson(t["geojson"], tolerance),
            "properties": props,
        })
    result = {
        "points": {"type": "FeatureCollection", "features": point_features},
        "lines": {"type": "FeatureCollection", "features": line_features},
        "meta": {
            "total": total, "shown": len(trails),
            "truncated": len(trails) < total,
            "scoped": bbox is not None,
            "effective_zoom": effective_zoom,
        },
    }
    body = json.dumps(result, separators=(",", ":")).encode("utf-8")
    _GEOJSON_RESPONSE_CACHE[cache_key] = body
    return Response(content=body, media_type="application/json")


@app.get("/api/trails/{trail_id}")
def api_get_trail(trail_id: int) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=True)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    return trail


@app.get("/api/trails/{trail_id}/profile")
def api_get_trail_profile(trail_id: int) -> dict[str, Any]:
    from app.gpx_utils import extract_elevation_profile

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    prof = extract_elevation_profile(
        path.read_bytes(),
        settings=load_settings(),
        trail_name=trail["name"],
        source=trail.get("source") or "",
        notes=trail.get("notes") or "",
    )
    return {"trail_id": trail_id, "name": trail["name"], **prof}


@app.get("/api/trails/{trail_id}/editable")
def api_get_editable_trail(trail_id: int) -> dict[str, Any]:
    import gpxpy

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    gpx = gpxpy.parse(text)

    segments: list[list[dict[str, Any]]] = []
    segment_origins: list[str] = []
    original_point_count = 0
    downsampled = False
    for trk in gpx.tracks:
        for seg in trk.segments:
            if len(seg.points) < 2:
                continue
            original_point_count += len(seg.points)
            pts = seg.points
            # Keep editable vertex count responsive (max ~120 vertices per
            # segment). This simplification is disclosed to the user via
            # downsampled/original_point_count — saving an edit writes the
            # simplified geometry as a NEW trail; the original is untouched.
            if len(pts) > 120:
                downsampled = True
                step = (len(pts) - 1) / 119.0
                pts = [pts[round(i * step)] for i in range(119)] + [pts[-1]]
            segments.append(
                [
                    {
                        "lat": round(p.latitude, 6),
                        "lon": round(p.longitude, 6),
                        "ele": round(p.elevation, 1) if p.elevation is not None else None,
                        "time": p.time.isoformat() if p.time is not None else None,
                    }
                    for p in pts
                ]
            )
            origin = "original"
            for ext in seg.extensions or []:
                tag = ext.tag.split("}")[-1] if isinstance(ext.tag, str) else ""
                if tag == "trail_origin" and ext.text:
                    val = ext.text.strip().lower()
                    if val in ("original", "modified", "added"):
                        origin = val
            segment_origins.append(origin)
    if not segments:
        for rte in gpx.routes:
            if len(rte.points) >= 2:
                original_point_count += len(rte.points)
                segments.append(
                    [
                        {
                            "lat": round(p.latitude, 6),
                            "lon": round(p.longitude, 6),
                            "ele": round(p.elevation, 1) if p.elevation is not None else None,
                            "time": p.time.isoformat() if p.time is not None else None,
                        }
                        for p in rte.points
                    ]
                )
                segment_origins.append("original")

    waypoints = [
        {
            "lat": round(w.latitude, 6),
            "lon": round(w.longitude, 6),
            "name": w.name or "Waypoint",
            "sym": w.symbol or "",
        }
        for w in gpx.waypoints
    ]

    return {
        "trail_id": trail_id,
        "name": trail["name"],
        "original_filename": trail["filename"],
        "country": trail["country"],
        "state": trail["state"],
        "gpx_date": trail.get("gpx_date") or "",
        "segments": segments,
        "segment_origins": segment_origins,
        "waypoints": waypoints,
        "downsampled": downsampled,
        "original_point_count": original_point_count,
        "editable_point_count": sum(len(seg) for seg in segments),
        "downsample_notice": (
            f"Editor simplified {original_point_count} points to "
            f"{sum(len(seg) for seg in segments)} vertices for responsiveness. "
            "Saving writes the simplified geometry as a new trail; the original file is unchanged."
            if downsampled else ""
        ),
    }


@app.post("/api/trails/{trail_id}/save-edit")
async def api_save_edited_trail(trail_id: int, req: SaveEditedTrailRequest) -> dict[str, Any]:
    import asyncio
    import xml.etree.ElementTree as ET
    import gpxpy.gpx
    from app.geocoder import sanitize_fs_name

    orig = get_trail_by_id(trail_id, include_geojson=False)
    if not orig:
        raise HTTPException(status_code=404, detail="Original trail not found")

    clean_new = sanitize_fs_name(req.new_name, "").strip()
    if not clean_new:
        raise HTTPException(status_code=400, detail="Please provide a valid new trail name.")

    orig_stem = Path(orig["filename"]).stem.strip().lower()
    if clean_new.lower() == orig_stem or f"{clean_new.lower()}.gpx" == orig["filename"].lower():
        raise HTTPException(
            status_code=400,
            detail="Cannot save under the same filename as the original downloaded trail. Please choose a different name.",
        )

    if len(req.segments) > MAX_EDIT_SEGMENTS:
        raise HTTPException(status_code=413, detail=f"Too many segments (limit {MAX_EDIT_SEGMENTS}).")
    if len(req.waypoints) > MAX_EDIT_WAYPOINTS:
        raise HTTPException(status_code=413, detail=f"Too many waypoints (limit {MAX_EDIT_WAYPOINTS}).")
    total_points = sum(len(seg) for seg in req.segments)
    if total_points > MAX_EDIT_TOTAL_POINTS or any(
        len(seg) > MAX_EDIT_POINTS_PER_SEGMENT for seg in req.segments
    ):
        raise HTTPException(
            status_code=413,
            detail=(
                f"Edited trail has too many points ({total_points}); limits are "
                f"{MAX_EDIT_POINTS_PER_SEGMENT} per segment / {MAX_EDIT_TOTAL_POINTS} total."
            ),
        )
    from app.gpx_utils import validate_coordinate

    for seg_idx, seg in enumerate(req.segments):
        for pt_idx, pt in enumerate(seg):
            try:
                validate_coordinate(pt.lat, pt.lon, f"segment {seg_idx} point {pt_idx}")
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
    for wp_idx, wp in enumerate(req.waypoints):
        try:
            validate_coordinate(wp.lat, wp.lon, f"waypoint {wp_idx}")
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    valid_pairs = [
        (seg, req.segment_origins[idx] if idx < len(req.segment_origins) else "original")
        for idx, seg in enumerate(req.segments)
        if len(seg) >= 2
    ]
    if not valid_pairs:
        raise HTTPException(status_code=400, detail="Trail must contain at least one segment with 2 or more points.")

    counts_origin = {"original": 0, "modified": 0, "added": 0}
    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails (GPX Editor)"
    gpx.name = clean_new

    track = gpxpy.gpx.GPXTrack(name=clean_new)
    gpx.tracks.append(track)
    for seg, raw_origin in valid_pairs:
        origin = raw_origin if raw_origin in counts_origin else "original"
        counts_origin[origin] += 1
        gseg = gpxpy.gpx.GPXTrackSegment()
        ext_el = ET.Element("trail_origin")
        ext_el.text = origin
        gseg.extensions.append(ext_el)
        for pt in seg:
            when = None
            if pt.time:
                from app.formats import _parse_time

                when = _parse_time(pt.time)
            gseg.points.append(
                gpxpy.gpx.GPXTrackPoint(
                    latitude=float(pt.lat),
                    longitude=float(pt.lon),
                    elevation=float(pt.ele) if pt.ele is not None else None,
                    time=when,
                )
            )
        track.segments.append(gseg)

    gpx.description = (
        f"Edited GPX (base: {orig['filename']}) — "
        f"{counts_origin['original']} original, {counts_origin['modified']} modified, "
        f"{counts_origin['added']} added segment(s)"
    )

    for wp in req.waypoints:
        gpx.waypoints.append(
            gpxpy.gpx.GPXWaypoint(
                latitude=float(wp.lat),
                longitude=float(wp.lon),
                name=wp.name.strip() or "Waypoint",
                symbol=wp.sym.strip() or None,
            )
        )

    xml_bytes = gpx.to_xml().encode("utf-8")
    settings = load_settings()

    def _do_save() -> dict[str, Any]:
        # Strictly prevent overwriting any existing file with the exact same name in target folder
        res = ingest_gpx_bytes(
            data=xml_bytes,
            original_filename=f"{clean_new}.gpx",
            source="edited",
            source_id=None,
            source_url=None,
            override_name=clean_new,
            allow_spatial_duplicate=True,
            settings=settings,
            difficulty=orig.get("difficulty") or "",
            activities=orig.get("activities") or [],
        )
        return res.to_dict()

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(get_worker_pool(), _do_save)
    if result["status"] != "imported":
        raise HTTPException(status_code=400, detail=result["message"])
    return result


@app.get("/api/trails/{trail_id}/download")
def api_download_trail(
    trail_id: int,
    fmt: str | None = Query(default=None),
) -> Response:
    from app.formats import export_gpx_as_geojson, export_gpx_as_kml, export_warnings

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    chosen = (fmt or load_settings().preferred_export_format or "gpx").lower().strip()
    stem = Path(trail["filename"]).stem

    if chosen in ("kml", "geojson"):
        raw = path.read_bytes()
        warnings = export_warnings(raw, chosen)
        headers = {"Content-Disposition": f'attachment; filename="{stem}.{chosen}"'}
        if warnings:
            headers["X-FindTrails-Export-Warnings"] = "; ".join(warnings)
        if chosen == "kml":
            return Response(
                content=export_gpx_as_kml(raw, trail["name"]),
                media_type="application/vnd.google-earth.kml+xml",
                headers=headers,
            )
        return Response(
            content=export_gpx_as_geojson(raw, trail["name"]),
            media_type="application/geo+json",
            headers=headers,
        )

    return FileResponse(
        path=str(path),
        media_type="application/gpx+xml",
        filename=trail["filename"],
    )


@app.post("/api/trails/{trail_id}/reveal")
def api_reveal_trail(trail_id: int) -> dict[str, str]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    if not path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    if sys.platform == "win32":
        norm_path = os.path.normpath(str(path.resolve()))
        subprocess.Popen(f'explorer /select,"{norm_path}"')
    elif sys.platform == "darwin":
        subprocess.Popen(["open", "-R", str(path)])
    else:
        subprocess.Popen(["xdg-open", str(path.parent)])
    return {"status": "ok", "path": str(path)}


@app.delete("/api/trails/{trail_id}")
def api_delete_trail(trail_id: int, delete_file: bool = Query(default=True)) -> dict[str, Any]:
    try:
        ok = delete_trail(trail_id, delete_file=delete_file)
    except DeleteTrailError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if not ok:
        raise HTTPException(status_code=404, detail="Trail not found")
    return {"deleted": True, "id": trail_id, "file_deleted": delete_file}


@app.get("/api/devices")
def api_list_devices() -> dict[str, Any]:
    # Dialog open: re-detect so a just-plugged-in device appears; the
    # result is the TTL snapshot per-file validation then reuses.
    return {"usb_devices": detect_usb_gps_devices(force_refresh=True)}


@app.get("/api/devices/trails")
def api_list_device_trails(root_dir: str | None = Query(default=None)) -> dict[str, Any]:
    try:
        return scan_device_trails(root_dir=root_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


def _norm_sync_name(name: str) -> str:
    import re
    s = Path(name or "").stem.lower()
    s = re.sub(r"[^a-z0-9]+", " ", s).strip()
    return s


def _device_trail_identity(dt: dict[str, Any]) -> tuple | None:
    """Geometry identity of a device trail (lightweight, cached; see devices)."""
    return device_trail_identity(dt)


def _is_activity_folder_name(folder: str) -> bool:
    f = (folder or "").strip().lower()
    return f in ("activity", "activities", "monitor", "sports", "workouts") or "activit" in f


@app.get("/api/devices/sync-plan")
def api_device_sync_plan(
    root_dir: str | None = Query(default=None),
    include_activities: bool = Query(default=False),
) -> dict[str, Any]:
    """
    Compute a non-destructive two-way sync plan between the connected Garmin device
    (or custom folder) and the local FindTrails library.
    """
    try:
        scan = scan_device_trails(root_dir=root_dir)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    dev_trails = scan.get("trails") or []
    usb_devices = scan.get("usb_devices") or []

    device_name = "Garmin Device"
    target_dir = ""
    if root_dir and root_dir.strip():
        rd = Path(root_dir.strip())
        device_name = rd.name or "Custom Folder"
        if rd.exists() and rd.is_dir():
            nf = rd / "NewFiles"
            gf = rd / "GARMIN" / "NewFiles"
            if nf.is_dir():
                target_dir = str(nf)
            elif gf.is_dir():
                target_dir = str(gf)
            else:
                target_dir = str(rd)
    elif usb_devices:
        device_name = usb_devices[0].get("name") or "Garmin Device"
        target_dir = usb_devices[0].get("target_dir") or ""

    local_trails = list_trails(include_geojson=False)

    # Identity is geometry (start/end/distance), never name alone: two
    # different trails can share a name, and the same trail can be renamed.
    # Name matches without geometry matches are surfaced as ambiguous.
    local_identities: set[tuple] = set()
    local_norm_names: set[str] = set()
    for lt in local_trails:
        try:
            local_identities.add(
                _trail_identity_key(
                    lt["start_lat"], lt["start_lon"], lt["end_lat"], lt["end_lon"],
                    lt.get("distance_km") or 0.0,
                )
            )
        except Exception:
            pass
        nm = _norm_sync_name(lt.get("name") or "")
        if nm:
            local_norm_names.add(nm)
        fp = lt.get("file_path") or ""
        if fp:
            fn = _norm_sync_name(Path(fp).name)
            if fn:
                local_norm_names.add(fn)

    device_identities: set[tuple] = set()
    device_norm_names: set[str] = set()
    to_import: list[dict[str, Any]] = []
    ambiguous: list[dict[str, Any]] = []
    already_synced = 0

    # One detection snapshot for the whole plan (empty for a typed custom
    # folder, whose files validate against the confirmed root), and
    # identities extracted in parallel with an (path, mtime, size) cache
    # so reopening the dialog does not re-parse every device file.
    _needed = [
        dt for dt in dev_trails
        if include_activities or not _is_activity_folder_name(str(dt.get("folder") or ""))
    ]
    _identities = dict(zip(
        (id(dt) for dt in _needed),
        device_trail_identities(_needed, devices=usb_devices),
    ))

    for dt in dev_trails:
        folder = str(dt.get("folder") or "")
        is_act = _is_activity_folder_name(folder)
        fname = str(dt.get("filename") or "")
        dname = str(dt.get("name") or fname)
        norm_fn = _norm_sync_name(fname)
        norm_dn = _norm_sync_name(dname)
        identity = None if (is_act and not include_activities) else _identities.get(id(dt))
        if not is_act:
            if norm_fn:
                device_norm_names.add(norm_fn)
            if norm_dn:
                device_norm_names.add(norm_dn)
            if identity is not None:
                device_identities.add(identity)

        if is_act and not include_activities:
            continue

        if identity is not None and identity in local_identities:
            already_synced += 1
            continue
        name_matches = (norm_fn and norm_fn in local_norm_names) or (
            norm_dn and norm_dn in local_norm_names
        )
        item = {
            "file_path": dt.get("file_path"),
            "name": dname,
            "filename": fname,
            "folder": folder,
        }
        if name_matches:
            # Same name, different (or unverifiable) geometry: do not guess.
            # Offered for import flagged ambiguous; ingest dedup decides.
            item["ambiguous"] = True
            item["ambiguous_reason"] = (
                "A library trail has this name but the geometry differs or "
                "could not be verified; importing will let dedup decide."
                if identity is not None
                else "A library trail has this name but this device file "
                "could not be parsed to verify geometry."
            )
            ambiguous.append(item)
        to_import.append(item)

    # Local trails that aren't on the device yet (skip recorded activities so Courses stay clean)
    to_push: list[dict[str, Any]] = []
    for lt in local_trails:
        src = str(lt.get("source") or "").lower()
        if src == "strava_activity":
            continue
        fp = Path(lt.get("file_path") or "")
        if not fp.exists():
            continue
        try:
            identity = _trail_identity_key(
                lt["start_lat"], lt["start_lon"], lt["end_lat"], lt["end_lon"],
                lt.get("distance_km") or 0.0,
            )
        except Exception:
            identity = None
        if identity is not None and identity in device_identities:
            continue
        nm = _norm_sync_name(lt.get("name") or "")
        fn = _norm_sync_name(fp.name)
        name_on_device = (nm and nm in device_norm_names) or (fn and fn in device_norm_names)
        to_push.append(
            {
                "id": lt["id"],
                "name": lt.get("name") or fp.stem,
                "filename": fp.name,
                # Same name on device but different geometry: pushing is
                # still offered (device copy gets a .bak, never silent
                # overwrite), flagged so the UI can warn.
                "ambiguous": bool(name_on_device),
            }
        )

    return {
        "device_name": device_name,
        "target_dir": target_dir,
        "can_push": bool(target_dir),
        "usb_devices": usb_devices,
        "to_import": to_import,
        "to_push": to_push,
        "ambiguous": ambiguous,
        "already_synced": already_synced,
    }


@app.post("/api/devices/import")
async def api_import_device_trails(req: DeviceImportRequest) -> dict[str, Any]:
    import asyncio

    if not req.file_paths:
        raise HTTPException(status_code=400, detail="No device trails selected.")

    settings = load_settings()
    loop = asyncio.get_running_loop()
    pool = get_worker_pool()

    # No filename-only pre-skip: a different course with the same filename
    # (or same file on another device) must not be swallowed. Ingest exact
    # SHA + spatial-shape dedup decides; source_id records device+filename.

    def _is_activity_path(fp_str: str) -> bool:
        import re as _re
        parts = _re.split(r"[|/\\]+", fp_str or "")
        return any(_is_activity_folder_name(p) for p in parts[:-1])

    def _import_one(fp_str: str) -> dict[str, Any]:
        try:
            from app.formats import convert_any_to_gpx

            is_activity = _is_activity_path(fp_str)
            raw, orig_name = read_device_file_bytes(fp_str)
            suffix = Path(orig_name).suffix.lower()
            if suffix == ".fit":
                gpx_bytes, fname = fit_bytes_to_gpx(raw, fallback_name=orig_name)
            elif suffix == ".gpx":
                gpx_bytes, fname = raw, orig_name
            else:
                gpx_bytes, fname = convert_any_to_gpx(raw, orig_name)
            res = ingest_gpx_bytes(
                data=gpx_bytes,
                original_filename=fname,
                source=f"device:{req.device_name}",
                source_id=f"{req.device_name}:{orig_name}",
                allow_spatial_duplicate=is_activity,
                settings=settings,
            )
            return {"filename": orig_name, **res.to_dict()}
        except Exception as exc:
            fallback_fn = Path(fp_str.split("|")[-1]).name
            return {"filename": fallback_fn, "status": "error", "message": str(exc)}

    results = await asyncio.gather(
        *(loop.run_in_executor(pool, _import_one, p) for p in req.file_paths)
    )
    return {"results": list(results)}


@app.post("/api/trails/{trail_id}/send-to-usb")
def api_send_to_usb(trail_id: int, req: SendToDeviceRequest) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    src_path = Path(trail["file_path"])
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")

    target_dir = (req.target_dir or "").strip()
    devices_snapshot = None
    if not target_dir:
        devices = detect_usb_gps_devices() or detect_usb_gps_devices(force_refresh=True)
        devices_snapshot = devices
        if not devices:
            raise HTTPException(
                status_code=404,
                detail="No Garmin USB drive detected. Plug in your watch or use Garmin Connect / Explore.",
            )
        target_dir = devices[0]["target_dir"]

    try:
        dest = copy_gpx_to_device(src_path, target_dir, devices=devices_snapshot)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to copy GPX to device: {exc}")

    return {"status": "sent", "destination": str(dest), "filename": dest.name}


@app.get("/api/strava/status")
def api_strava_status() -> dict[str, Any]:
    from app.strava import is_strava_connected

    s = load_settings()
    return {
        "configured": bool(s.strava_client_id and s.strava_client_secret),
        "connected": is_strava_connected(s),
        "athlete_id": s.strava_athlete_id,
        "athlete_name": s.strava_athlete_name,
    }


@app.get("/api/strava/auth-url")
def api_strava_auth_url(request: Request) -> dict[str, Any]:
    from app.strava import build_strava_auth_url

    s = load_settings()
    redirect_uri = f"{str(request.base_url).rstrip('/')}/api/strava/callback"
    try:
        url = build_strava_auth_url(s, redirect_uri)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"auth_url": url, "redirect_uri": redirect_uri}


@app.get("/api/strava/callback")
async def api_strava_callback(
    code: str | None = Query(default=None),
    error: str | None = Query(default=None),
    state: str | None = Query(default=None),
):
    from app.strava import consume_oauth_state, exchange_strava_code

    if error or not code or not consume_oauth_state(state):
        return RedirectResponse(url="/?strava=error", status_code=302)
    try:
        await exchange_strava_code(code, load_settings())
        return RedirectResponse(url="/?strava=connected", status_code=302)
    except Exception:
        return RedirectResponse(url="/?strava=error", status_code=302)


@app.post("/api/strava/disconnect")
def api_strava_disconnect() -> dict[str, Any]:
    s = load_settings()
    s.strava_access_token = ""
    s.strava_refresh_token = ""
    s.strava_token_expires_at = 0
    s.strava_athlete_id = 0
    s.strava_athlete_name = ""
    save_settings(s)
    return {"status": "disconnected"}


@app.get("/api/strava/items")
async def api_strava_items() -> dict[str, Any]:
    from app.strava import list_strava_items

    s = load_settings()
    try:
        items = await list_strava_items(s)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Strava fetch failed: {exc}")
    return {"athlete_name": s.strava_athlete_name, "count": len(items), "items": items}


@app.post("/api/strava/import")
async def api_strava_import(req: StravaImportRequest) -> dict[str, Any]:
    import asyncio

    from app.strava import download_strava_item_gpx

    if not req.items:
        raise HTTPException(status_code=400, detail="No Strava items selected.")
    settings = load_settings()
    results: list[dict[str, Any]] = []
    for it in req.items:
        try:
            gpx_bytes, fname = await download_strava_item_gpx(
                it.kind, it.strava_id, it.name, settings
            )
            # Ingest parses GPX and may call the DEM synchronously; keep it
            # off the event loop so heartbeat/API stay responsive.
            loop = asyncio.get_running_loop()
            res = await loop.run_in_executor(
                get_worker_pool(),
                lambda gpx_bytes=gpx_bytes, fname=fname, it=it: ingest_gpx_bytes(
                    data=gpx_bytes,
                    original_filename=fname,
                    source="strava",
                    source_id=f"{it.kind.lower()}:{it.strava_id}",
                    allow_spatial_duplicate=True,
                    settings=settings,
                ),
            )
            results.append({"name": it.name, **res.to_dict()})
        except Exception as exc:
            results.append({"name": it.name, "status": "error", "message": str(exc)})
    return {"results": results}


@app.post("/api/trails/{trail_id}/send-to-strava")
async def api_send_to_strava(trail_id: int) -> dict[str, Any]:
    from app.strava import upload_gpx_to_strava

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    src_path = Path(trail["file_path"])
    if not src_path.exists():
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    try:
        return await upload_gpx_to_strava(src_path, trail["name"], load_settings())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Strava upload failed: {exc}")


@app.post("/api/import")
async def api_import_files(
    files: list[UploadFile] = File(...),
    allow_spatial_duplicate: bool = Form(default=True),
) -> dict[str, Any]:
    import asyncio

    settings = load_settings()
    if len(files) > MAX_UPLOAD_FILES:
        raise HTTPException(
            status_code=413,
            detail=f"Too many files at once ({len(files)}; limit is {MAX_UPLOAD_FILES}). "
            "Import in smaller batches.",
        )
    raw_items: list[tuple[str, bytes]] = []
    total_bytes = 0
    for upload in files:
        fname = upload.filename or "upload.gpx"
        chunks: list[bytes] = []
        size = 0
        while True:
            chunk = await upload.read(65536)
            if not chunk:
                break
            size += len(chunk)
            total_bytes += len(chunk)
            if size > MAX_UPLOAD_FILE_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"'{fname}' is too large (limit is "
                    f"{MAX_UPLOAD_FILE_BYTES // (1024 * 1024)} MB per trail file).",
                )
            if total_bytes > MAX_UPLOAD_TOTAL_BYTES:
                raise HTTPException(
                    status_code=413,
                    detail=f"Upload batch is too large (limit is "
                    f"{MAX_UPLOAD_TOTAL_BYTES // (1024 * 1024)} MB total). "
                    "Import in smaller batches.",
                )
            chunks.append(chunk)
        raw_items.append((fname, b"".join(chunks)))

    loop = asyncio.get_running_loop()
    pool = get_worker_pool()

    def _ingest_one(item: tuple[str, bytes]) -> dict[str, Any]:
        from app.formats import convert_any_to_gpx

        fname, content = item
        try:
            gpx_bytes, gpx_name = convert_any_to_gpx(content, fname)
        except Exception as exc:
            return {"filename": fname, "status": "error", "message": str(exc)}
        res = ingest_gpx_bytes(
            data=gpx_bytes,
            original_filename=gpx_name,
            source="upload",
            allow_spatial_duplicate=allow_spatial_duplicate,
            settings=settings,
        )
        return {"filename": fname, **res.to_dict()}

    results = await asyncio.gather(
        *(loop.run_in_executor(pool, _ingest_one, item) for item in raw_items)
    )
    return {"results": list(results), "worker_threads": MAX_WORKERS}


@app.post("/api/import-url")
async def api_import_url(req: ImportUrlRequest) -> dict[str, Any]:
    import re
    from app.sources.base import USER_AGENT

    raw_url = req.url.strip()
    try:
        await validate_public_url(raw_url)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    settings = load_settings()

    # Handle RideWithGPS route URLs directly via our adapter
    rw_match = re.search(r"ridewithgps\.com/routes/(\d+)", raw_url)
    if rw_match:
        rid = rw_match.group(1)
        adapter = get_source("ridewithgps")
        try:
            gpx_bytes, fname = await adapter.download_gpx(rid, f"RideWithGPS {rid}")
        except Exception as exc:
            raise HTTPException(status_code=502, detail=f"Failed to fetch RideWithGPS route: {exc}")
        import asyncio

        loop = asyncio.get_running_loop()
        res = await loop.run_in_executor(
            get_worker_pool(),
            lambda: ingest_gpx_bytes(
                data=gpx_bytes,
                original_filename=fname,
                source="ridewithgps",
                source_id=rid,
                source_url=raw_url,
                allow_spatial_duplicate=req.allow_spatial_duplicate,
                settings=settings,
            ),
        )
        return res.to_dict()

    # Handle CalTopo shared map URLs (https://caltopo.com/m/XXXX -> /m/XXXX.gpx)
    fetch_url = raw_url
    source_tag = "url_import"
    source_id = None
    ct_match = re.search(r"caltopo\.com/m/([A-Za-z0-9]+)", raw_url)
    if ct_match:
        map_id = ct_match.group(1)
        fetch_url = f"https://caltopo.com/m/{map_id}.gpx"
        source_tag = "caltopo"
        source_id = map_id

    try:
        data, fetch_url = await fetch_public_url_capped(
            fetch_url, headers={"User-Agent": USER_AGENT}, timeout=25.0
        )
    except (UnsafeUrlError, ResponseTooLargeError) as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Failed to download GPX from URL: {exc}")

    from app.formats import convert_any_to_gpx

    fname = Path(fetch_url.split("?")[0]).name or "imported.gpx"
    if Path(fname).suffix.lower() not in (".gpx", ".kml", ".kmz", ".geojson", ".json", ".fit", ".tcx"):
        fname += ".gpx"

    def _convert_and_ingest() -> dict[str, Any]:
        gpx_bytes, gpx_name = convert_any_to_gpx(data, fname)
        res = ingest_gpx_bytes(
            data=gpx_bytes,
            original_filename=gpx_name,
            source=source_tag,
            source_id=source_id,
            source_url=raw_url,
            allow_spatial_duplicate=req.allow_spatial_duplicate,
            settings=settings,
        )
        return res.to_dict()

    import asyncio

    loop = asyncio.get_running_loop()
    try:
        return await loop.run_in_executor(get_worker_pool(), _convert_and_ingest)
    except Exception as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/library/scan")
def api_scan_library() -> dict[str, Any]:
    counts = scan_library_folder()
    return {"status": "ok", "counts": counts}


@app.post("/api/library/enrich")
def api_enrich_library() -> dict[str, Any]:
    counts = enrich_library_trails()
    return {"status": "ok", "counts": counts}


@app.post("/api/trails/{trail_id}/enrich-elevation")
async def api_enrich_single_trail(trail_id: int) -> dict[str, Any]:
    import asyncio
    from app.gpx_utils import extract_elevation_profile
    from app.organizer import enrich_trail_by_id

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(get_worker_pool(), enrich_trail_by_id, trail_id)
    if result is None:
        raise HTTPException(status_code=404, detail="Trail not found")
    trail = get_trail_by_id(trail_id, include_geojson=False)
    prof = None
    if trail:
        p = Path(trail["file_path"])
        if p.exists():
            settings = load_settings()
            prof = await loop.run_in_executor(
                get_worker_pool(),
                lambda: extract_elevation_profile(
                    p.read_bytes(),
                    settings=settings,
                    trail_name=trail["name"],
                    source=trail.get("source") or "",
                    notes=trail.get("notes") or "",
                ),
            )
    return {
        **result,
        "profile": prof,
    }


@app.patch("/api/trails/{trail_id}/meta")
def api_update_trail_meta(trail_id: int, req: TrailMetaRequest) -> dict[str, Any]:
    updated = update_trail_meta(trail_id, user_rating=req.user_rating, notes=req.notes)
    if not updated:
        raise HTTPException(status_code=404, detail="Trail not found")
    return updated


@app.get("/api/sources")
def api_sources() -> dict[str, Any]:
    return {"sources": list_sources()}


@app.get("/api/ideas/search")
async def api_ideas_search(
    query: str = Query(..., min_length=1),
    recency: str = Query(default="year"),
) -> dict[str, Any]:
    from app.ideas import search_trail_ideas

    return await search_trail_ideas(query=query, recency=recency, settings=load_settings())


@app.get("/api/explore/plan")
def api_explore_plan(
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
    refresh: bool = Query(default=False),
) -> dict[str, Any]:
    from app.explore import plan_explore_tiles

    return plan_explore_tiles(south, north, west, east, refresh=refresh)


@app.get("/api/explore/bbox")
async def api_explore_bbox(
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
    refresh: bool = Query(default=False),
    tile_key: str | None = Query(default=None),
    zoom: float | None = Query(default=None),
) -> dict[str, Any]:
    from app.explore import explore_bbox

    try:
        return await explore_bbox(
            south, north, west, east, refresh=refresh, tile_key=tile_key, zoom=zoom
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Explore scan failed: {exc}")


@app.get("/api/explore/bbox/stream")
async def api_explore_bbox_stream(
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
    refresh: bool = Query(default=False),
    tile_key: str | None = Query(default=None),
    zoom: float | None = Query(default=None),
):
    from fastapi.responses import StreamingResponse
    from app.explore import stream_explore_bbox

    async def _ndjson_gen():
        try:
            async for evt in stream_explore_bbox(
                south, north, west, east, refresh=refresh, tile_key=tile_key, zoom=zoom
            ):
                yield json.dumps(evt, separators=(",", ":")) + "\n"
        except ValueError as exc:
            yield json.dumps({"event": "error", "detail": str(exc)}) + "\n"
        except Exception as exc:
            yield json.dumps({"event": "error", "detail": f"Explore scan failed: {exc}"}) + "\n"

    return StreamingResponse(
        _ndjson_gen(),
        media_type="application/x-ndjson",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.get("/api/explore/cached")
async def api_explore_cached(
    request: Request,
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
    zoom: float | None = Query(default=None),
) -> dict[str, Any]:
    """Cached discovered + library bundle, decimated by zoom.

    Split from /api/explore/plan (tiles only) so scanning starts without
    waiting for geometry; repeat pans hit the fingerprint response cache.
    Aborted pans (client disconnected) skip the build entirely instead
    of stacking zombie work on the worker pool.
    """
    import asyncio

    from app.explore import get_cached_explore_bbox

    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail="Client disconnected")
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_worker_pool(), get_cached_explore_bbox, south, north, west, east, zoom
    )


@app.get("/api/explore/clusters")
def api_explore_clusters(
    south: float | None = Query(default=None),
    north: float | None = Query(default=None),
    west: float | None = Query(default=None),
    east: float | None = Query(default=None),
) -> dict[str, Any]:
    from app.database import list_cluster_points

    bbox = None
    if south is not None and north is not None and west is not None and east is not None:
        bbox = (south, north, west, east)
    pts = list_cluster_points(bbox=bbox)
    return {
        "count": len(pts),
        "geojson": {
            "type": "FeatureCollection",
            "features": [
                {
                    "type": "Feature",
                    "geometry": {"type": "Point", "coordinates": [p["lon"], p["lat"]]},
                    "properties": {"name": p["name"], "kind": p["kind"]},
                }
                for p in pts
            ],
        },
    }


@app.get("/api/cache/stats")
def api_cache_stats() -> dict[str, Any]:
    from app.database import get_cache_stats

    return get_cache_stats()


@app.delete("/api/cache")
def api_clear_cache() -> dict[str, Any]:
    from app.database import clear_discovered_cache
    from app.http_client import _OSM_BBOX_CACHE

    removed = clear_discovered_cache()
    _OSM_BBOX_CACHE.clear()
    # Tile cache is a location-history record; the same wipe covers it.
    tiles = tile_cache.clear()
    return {"cleared": removed, "tiles_cleared": tiles["tiles"],
            "tile_bytes_cleared": tiles["bytes"]}


@app.get("/api/tiles/stats")
def api_tile_cache_stats() -> dict[str, Any]:
    settings = load_settings()
    return {**tile_cache.stats(), "enabled": settings.tile_cache_enabled,
            "cap_mb": settings.tile_cache_max_mb,
            "sources": sorted(TILE_SOURCES)}


@app.delete("/api/tiles/cache")
def api_clear_tile_cache() -> dict[str, Any]:
    tiles = tile_cache.clear()
    return {"tiles_cleared": tiles["tiles"], "tile_bytes_cleared": tiles["bytes"]}


@app.get("/api/tiles/{source}/{z}/{x}/{y}.png")
async def api_tile(source: str, z: int, x: int, y: int) -> Response:
    """Passive tile proxy/cache for permitted sources only.

    Esri satellite and RainViewer radar are not in TILE_SOURCES and are
    never proxied or stored; the frontend loads them directly.
    """
    src = TILE_SOURCES.get(source)
    if src is None or not validate_tile_coords(src, z, x, y):
        raise HTTPException(status_code=400, detail="Unknown tile source or coordinates")
    settings = load_settings()
    status, body, ctype, state = await tile_cache.get_tile(
        source, z, x, y,
        enabled=settings.tile_cache_enabled,
        cap_bytes=settings.tile_cache_max_mb * 1024 * 1024,
    )
    if status != 200:
        raise HTTPException(status_code=status, detail="Tile unavailable")
    return Response(content=body, media_type=ctype, headers={
        "Cache-Control": "private, max-age=86400",
        "X-FindTrails-Tile-Cache": state,
    })


@app.get("/api/discover/search")
async def api_discover_search(
    source: str = Query(default="all"),
    query: str = Query(..., min_length=1),
    max_results: int | None = Query(default=None, ge=10, le=1000),
) -> dict[str, Any]:
    import asyncio
    from app.sources import SOURCES

    settings = load_settings()
    limit = max_results or settings.max_prefetch_results

    if source == "all":
        from app.regions import detect_region_from_query, is_us_only_source
        from app.web_search import search_web_trails

        per_source_limit = max(25, min(100, limit))
        detected_region = detect_region_from_query(query)

        # Smart region routing: only query databases relevant to the target region
        selected_sids: list[str] = []
        for sid in SOURCES:
            if is_us_only_source(sid):
                if detected_region in ("us", "global"):
                    selected_sids.append(sid)
            elif sid in ("parks_canada", "bc_trails"):
                if detected_region == "canada":
                    selected_sids.append(sid)
            elif sid in ("nz_doc", "au_qld_parks"):
                if detected_region == "oceania":
                    selected_sids.append(sid)
            elif sid in ("ch_swisstopo", "no_kartverket", "uk_national_trails"):
                if detected_region == "europe":
                    selected_sids.append(sid)
            else:
                # Global adapters (OSM, RideWithGPS, Waymarked Trails)
                selected_sids.append(sid)

        async def _run_one(sid: str):
            adapter = SOURCES[sid]
            try:
                items = await adapter.search(query=query, max_results=per_source_limit)
                return sid, adapter.label, items, None
            except Exception as exc:
                return sid, adapter.label, [], str(exc)

        source_tasks = [_run_one(sid) for sid in selected_sids]
        web_task = search_web_trails(query, settings)
        all_done = await asyncio.gather(*source_tasks, web_task)
        outcomes = all_done[:-1]
        web_results = all_done[-1]

        from app.database import get_all_existing_source_keys

        loop = asyncio.get_running_loop()
        saved_keys = await loop.run_in_executor(get_worker_pool(), get_all_existing_source_keys)
        payload: list[dict[str, Any]] = []
        source_summary: list[dict[str, Any]] = []

        for sid, label, items, err in outcomes:
            for item in items:
                item.already_downloaded = f"{sid}::{item.source_id}" in saved_keys
                row = item.to_dict()
                row["source_label"] = label
                payload.append(row)
            source_summary.append(
                {"source": sid, "label": label, "count": len(items), "error": err}
            )

        return {
            "source": "all",
            "query": query,
            "detected_region": detected_region,
            "count": len(payload),
            "source_summary": source_summary,
            "web_results": web_results,
            "results": payload,
        }

    try:
        adapter = get_source(source)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

    try:
        items = await adapter.search(query=query, max_results=limit)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Search failed for {adapter.label}: {exc}")

    existing_ids = get_existing_source_ids(source)
    payload = []
    for item in items:
        item.already_downloaded = item.source_id in existing_ids
        row = item.to_dict()
        row["source_label"] = adapter.label
        payload.append(row)

    return {
        "source": source,
        "query": query,
        "count": len(payload),
        "source_summary": [
            {"source": source, "label": adapter.label, "count": len(payload), "error": None}
        ],
        "results": payload,
    }


@app.get("/api/discover/preview")
async def api_discover_preview(
    source: str = Query(...),
    source_id: str = Query(...),
    name: str = Query(default="Trail"),
    activities: str = Query(default=""),
) -> dict[str, Any]:
    import asyncio
    from app.elevation import enrich_gpx_elevation
    from app.geocoder import reverse_geocode_offline
    from app.gpx_utils import extract_elevation_profile, parse_gpx_bytes

    try:
        adapter = get_source(source)
    except KeyError:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")

    def _process_preview(raw_bytes: bytes, fname: str) -> dict[str, Any]:
        parsed = parse_gpx_bytes(raw_bytes, fallback_name=fname, override_name=name)
        gpx_data = raw_bytes
        if parsed.elevation_gain_m == 0.0 and parsed.elevation_loss_m == 0.0:
            enriched, did = enrich_gpx_elevation(raw_bytes)
            if did:
                gpx_data = enriched
                parsed = parse_gpx_bytes(gpx_data, fallback_name=fname, override_name=name)
        country, state = reverse_geocode_offline(parsed.start_lat, parsed.start_lon)
        prof = extract_elevation_profile(
            gpx_data,
            settings=load_settings(),
            trail_name=parsed.name,
            source=source,
            activities=activities,
        )
        return {
            "source": source,
            "source_id": source_id,
            "name": parsed.name,
            "country": country,
            "state": state,
            "route_type": parsed.route_type,
            "distance_km": parsed.distance_km,
            "elevation_gain_m": parsed.elevation_gain_m,
            "elevation_loss_m": parsed.elevation_loss_m,
            "min_lat": parsed.min_lat,
            "max_lat": parsed.max_lat,
            "min_lon": parsed.min_lon,
            "max_lon": parsed.max_lon,
            "geojson": json.loads(parsed.geojson_str),
            **prof,
        }

    try:
        gpx_bytes, fname = await adapter.download_gpx(source_id, fallback_name=name)
        loop = asyncio.get_running_loop()
        return await loop.run_in_executor(get_worker_pool(), _process_preview, gpx_bytes, fname)
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Could not preview trail: {exc}")


@app.post("/api/downloads/enqueue")
async def api_downloads_enqueue(req: EnqueueRequest) -> dict[str, Any]:
    if not req.items:
        raise HTTPException(status_code=400, detail="No items selected.")
    return await download_manager.enqueue([it.model_dump() for it in req.items])


@app.get("/api/downloads/status")
def api_downloads_status() -> dict[str, Any]:
    return download_manager.get_status()


@app.post("/api/downloads/pause")
async def api_downloads_pause() -> dict[str, Any]:
    return download_manager.pause()


@app.post("/api/downloads/resume")
async def api_downloads_resume() -> dict[str, Any]:
    return download_manager.resume()


@app.post("/api/downloads/cancel")
async def api_downloads_cancel() -> dict[str, Any]:
    return download_manager.cancel()


@app.post("/api/downloads/clear")
async def api_downloads_clear() -> dict[str, Any]:
    return download_manager.clear_finished()


@app.get("/api/settings/recorded-paces")
async def api_recorded_paces() -> dict[str, Any]:
    import asyncio
    from app.gpx_utils import analyze_recorded_paces

    settings = load_settings()
    trails = list_trails(include_geojson=False)
    loop = asyncio.get_running_loop()
    return await loop.run_in_executor(
        get_worker_pool(),
        analyze_recorded_paces,
        trails,
        settings.hike_climb_ft_per_hr,
    )


@app.get("/api/settings")
def api_get_settings() -> dict[str, Any]:
    return {
        "settings": public_settings(load_settings()),
        "watcher": downloads_watcher.get_status(),
    }


@app.put("/api/settings")
def api_put_settings(new_settings: AppSettings) -> dict[str, Any]:
    cur = load_settings()
    # Masked secrets mean "keep stored value"; empty clears a user-typed
    # secret; OAuth tokens are preserved unless the Strava client changed.
    merged = merge_settings_update(cur, new_settings)
    saved = save_settings(merged)
    _set_gzip_enabled(saved.gzip_enabled)
    downloads_watcher.sync_with_settings(saved)
    return {
        "settings": public_settings(saved),
        "watcher": downloads_watcher.get_status(),
    }


UI_STATE_FILE = DATA_DIR / "ui_state.json"
_GEOCODE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=256, ttl_seconds=None)


@app.get("/api/geocode")
async def api_geocode(q: str = Query(..., min_length=2, max_length=120)) -> dict[str, Any]:
    import time
    from app.http_client import get_async_client

    key = q.strip().lower()
    now = time.monotonic()
    cached = _GEOCODE_CACHE.get(key)
    if cached and (now - cached[0]) < 1800.0:
        return {"query": q, "results": cached[1]}

    client = get_async_client()
    try:
        resp = await client.get(
            "https://nominatim.openstreetmap.org/search",
            params={
                "q": q.strip(),
                "format": "jsonv2",
                "limit": "6",
                "accept-language": "en",
            },
            headers={"Accept-Language": "en"},
            timeout=8.0,
        )
        if resp.status_code != 200:
            return {"query": q, "results": []}
        raw = resp.json() or []
    except Exception:
        return {"query": q, "results": []}

    results: list[dict[str, Any]] = []
    for item in raw:
        try:
            lat = float(item["lat"])
            lon = float(item["lon"])
            bb = item.get("boundingbox") or []
            if len(bb) == 4:
                south, north, west, east = float(bb[0]), float(bb[1]), float(bb[2]), float(bb[3])
            else:
                south, north, west, east = lat - 0.15, lat + 0.15, lon - 0.15, lon + 0.15
            results.append(
                {
                    "name": (item.get("name") or item.get("display_name", "").split(",")[0]).strip(),
                    "display_name": (item.get("display_name") or "").strip(),
                    "type": (item.get("type") or item.get("addresstype") or "").replace("_", " ").strip(),
                    "lat": round(lat, 5),
                    "lon": round(lon, 5),
                    "bbox": [round(west, 5), round(south, 5), round(east, 5), round(north, 5)],
                }
            )
        except Exception:
            continue

    _GEOCODE_CACHE[key] = (now, results)
    return {"query": q, "results": results}


@app.get("/api/ui-state")
def api_get_ui_state() -> dict[str, Any]:
    if not UI_STATE_FILE.exists():
        return {}
    try:
        data = json.loads(UI_STATE_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


@app.post("/api/ui-state")
async def api_save_ui_state(request: Request) -> dict[str, Any]:
    try:
        raw = await request.body()
        if len(raw) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="UI state payload too large")
        data = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object")
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        tmp = UI_STATE_FILE.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, separators=(",", ":")), encoding="utf-8")
        tmp.replace(UI_STATE_FILE)
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid UI state: {exc}")
