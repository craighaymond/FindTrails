from __future__ import annotations

import asyncio
import hashlib
import json
import os
import subprocess
import sys
import threading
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
    get_library_fingerprint,
    get_library_summary,
    get_trail_by_id,
    get_trails_by_ids,
    init_db,
    insert_trail,
    list_trails,
    update_pin_trail,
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
from app.elevation import enrich_gpx_elevation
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
    get_or_create_token,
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
from app.snapshots import (
    MAX_SNAPSHOT_BYTES,
    MAX_THUMB_BYTES,
    SnapshotError,
    delete_snapshot,
    get_snapshot,
    get_snapshot_thumb,
    list_snapshots,
    save_snapshot,
    save_snapshot_thumb,
)
from app.sources import get_source, list_sources
from app.threading_pool import MAX_WORKERS, get_worker_pool, shutdown_worker_pool
from app.tile_cache import TILE_SOURCES, tile_cache, validate_tile_coords
from app.updater import apply_update, check_for_update
from app.version import APP_VERSION
from app.watcher import downloads_watcher

STATIC_DIR = (BUNDLE_ROOT / "app" / "static") if IS_FROZEN else (Path(__file__).resolve().parent / "static")

# Versioned immutable shell assets. index.html references app.js/css/
# maplibre/favicon as ?v=<token>; the token is APP_VERSION plus a hash
# of each shell file's (mtime_ns, size), so it changes on every release
# AND on any same-version rebuild/dev edit — a browser can cache the
# versioned URL immutably without ever serving a stale app.js after an
# update. The index itself stays no-cache with an ETag, so a repeat
# load is one tiny 304 and zero asset revalidations.
_SHELL_ASSETS = (
    "app.js",
    "styles.css",
    "favicon.svg",
    "vendor/maplibre/maplibre-gl.js",
    "vendor/maplibre/maplibre-gl.css",
)
_ASSET_TOKEN_CACHE: dict[str, Any] = {}


def _asset_token() -> str:
    stats = []
    for rel in _SHELL_ASSETS:
        try:
            st = (STATIC_DIR / rel).stat()
            stats.append((rel, st.st_mtime_ns, st.st_size))
        except OSError:
            stats.append((rel, 0, 0))
    key = tuple(stats)
    cached = _ASSET_TOKEN_CACHE.get("entry")
    if cached is not None and cached[0] == key:
        return cached[1]
    digest = hashlib.sha256(repr(key).encode()).hexdigest()[:12]
    token = f"{APP_VERSION}-{digest}"
    _ASSET_TOKEN_CACHE["entry"] = (key, token)
    return token


_INDEX_CACHE: dict[str, Any] = {}


def _index_body_and_etag() -> tuple[bytes, str]:
    index_path = STATIC_DIR / "index.html"
    st = index_path.stat()
    token = _asset_token()
    key = (st.st_mtime_ns, st.st_size, token)
    cached = _INDEX_CACHE.get("entry")
    if cached is not None and cached[0] == key:
        return cached[1], cached[2]
    body = index_path.read_bytes().replace(
        b"__FT_ASSET_TOKEN__", token.encode("ascii"))
    etag = '"' + hashlib.sha256(body).hexdigest()[:24] + '"'
    _INDEX_CACHE["entry"] = (key, body, etag)
    return body, etag


@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    settings = load_settings()
    _set_gzip_enabled(settings.gzip_enabled)
    _set_tile_cache_settings(settings.tile_cache_enabled, settings.tile_cache_max_mb)
    downloads_watcher.sync_with_settings(settings)
    # Warm up the offline reverse-geocoder KD-Tree in background so first user search is instant
    get_worker_pool().submit(warm_up_geocoder)
    # Start low-priority GPX health checker (runs after 6s idle, only checks new/changed files)
    gpx_health_checker.start(initial_delay_sec=6.0)
    yield
    gpx_health_checker.stop()
    downloads_watcher.stop()
    await tile_cache.aclose()
    await close_http_clients()
    shutdown_worker_pool()


app = FastAPI(title="FindTrails", version="1.0.0", lifespan=lifespan)

# Gzip & tile-cache settings are cached in memory and refreshed on settings
# save — never a settings-file read per request.
_gzip_enabled_cache: bool | None = None
_tile_cache_settings: tuple[bool, int] | None = None


def _get_tile_cache_settings() -> tuple[bool, int]:
    global _tile_cache_settings
    if _tile_cache_settings is None:
        s = load_settings()
        _tile_cache_settings = (bool(s.tile_cache_enabled), int(s.tile_cache_max_mb))
    return _tile_cache_settings


def _set_tile_cache_settings(enabled: bool, max_mb: int) -> None:
    global _tile_cache_settings
    _tile_cache_settings = (bool(enabled), int(max_mb))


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
    # Rebuild turn cues from geometry and send a planned course
    # (GPX route + course points) instead of the raw track. Default
    # on; falls back to the original file if geometry cannot parse.
    include_turn_cues: bool = True
    confirm_over_limit: bool = False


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
    # Per-point heart rate (gpxtpx:hr), carried through the editor.
    hr: float | None = Field(default=None, ge=0.0, le=400.0)

    @field_validator("lat", "lon", "ele", "hr", mode="after")
    @classmethod
    def _finite(cls, v: float | None) -> float | None:
        import math

        if v is not None and not math.isfinite(v):
            raise ValueError("coordinate/elevation must be a finite number")
        return v


class EditWaypoint(BaseModel):
    lat: float = Field(ge=-90.0, le=90.0)
    lon: float = Field(ge=-180.0, le=180.0)
    name: str = Field(default="Waypoint", max_length=500)
    sym: str = Field(default="", max_length=200)
    ele: float | None = None
    desc: str = Field(default="", max_length=5_000)
    # Alias accepted from clients that spell it out; merged with desc.
    description: str = Field(default="", max_length=5_000)
    time: str | None = None

    @field_validator("lat", "lon", "ele", mode="after")
    @classmethod
    def _finite(cls, v: float | None) -> float | None:
        import math

        if v is not None and not math.isfinite(v):
            raise ValueError("coordinate/elevation must be a finite number")
        return v


class EditTrack(BaseModel):
    """Per-track metadata, aligned by track_index (see segment_track_indexes)."""

    name: str | None = Field(default=None, max_length=500)
    desc: str = Field(default="", max_length=5_000)
    description: str = Field(default="", max_length=5_000)


# Save-edit payload caps: generous for real trails, bounded against abuse.
MAX_EDIT_SEGMENTS = 200
MAX_EDIT_POINTS_PER_SEGMENT = 50_000
MAX_EDIT_TOTAL_POINTS = 200_000
MAX_EDIT_WAYPOINTS = 1_000
# Editable vertices per segment. Raised 120 -> 500: the editor frontend
# renders/handles every returned point, and 500 shape-aware (Douglas-
# Peucker) vertices keep switchback apexes a 120-point uniform stride
# cut off, while still bounding payload/DOM size on huge recordings.
EDITABLE_MAX_POINTS_PER_SEGMENT = 500
_GPXTPX_NS = "http://www.garmin.com/xmlschemas/TrackPointExtension/v1"
# Serializes the ingest step of editor saves only (see _build_and_save: the
# thread-scoped suppression of ingest's own auto-enrich).
_EDITOR_INGEST_LOCK = threading.Lock()


class SaveEditedTrailRequest(BaseModel):
    new_name: str
    segments: list[list[EditPoint]]
    segment_origins: list[str] = []
    # Parallel to segments: which track each segment belongs to. Absent
    # (older clients) means every segment goes in a single track.
    segment_track_indexes: list[int] = []
    # Track metadata aligned by track_index; absent means name tracks
    # after new_name (the pre-multi-track behavior).
    tracks: list[EditTrack] = []
    track_name: str | None = Field(default=None, max_length=500)
    track_desc: str = Field(default="", max_length=5_000)
    description: str = Field(default="", max_length=5_000)
    waypoints: list[EditWaypoint] = []
    enrich_elevation: bool = True
    # "as_new": Save As (new library trail, name must differ).
    # "overwrite": Save (replace this trail in place, .bak kept).
    mode: str = Field(default="as_new", pattern="^(as_new|overwrite)$")


class SnapCandidatesRequest(BaseModel):
    points: list[EditPoint] = Field(min_length=3, max_length=5_000)
    trail_id: int | None = None
    activity: str = Field(default="hiking", max_length=32)
    allow_highways: bool = False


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
    if path == "/":
        response.headers.setdefault("Cache-Control", "no-cache")
    elif path.startswith("/static/"):
        v_param = request.query_params.get("v")
        if v_param is not None and v_param == _asset_token():
            # Versioned shell asset: the URL changes whenever the file
            # does (see _asset_token), so the browser never needs to
            # revalidate this copy.
            response.headers["Cache-Control"] = (
                "private, max-age=31536000, immutable")
        elif path.endswith(".pbf"):
            # Glyph ranges only change with a vendored-font update;
            # a month of browser cache + ETag revalidation after.
            response.headers["Cache-Control"] = "private, max-age=2592000"
        else:
            # Unversioned: revalidate every load; StaticFiles ETags
            # turn unchanged assets into tiny 304s, while app updates
            # are still picked up immediately.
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
        get_or_create_token(),
        httponly=True,
        secure=(request.url.scheme == "https"),
        samesite="lax",
        path="/",
        max_age=60 * 60 * 24 * 365,
    )
    return response


@app.get("/")
def serve_index(request: Request) -> Response:
    # Conditional GET: FileResponse ignored If-None-Match and resent
    # the full 99 KB index on every load. The body embeds the current
    # asset token, so its ETag changes exactly when the shell does.
    body, etag = _index_body_and_etag()
    headers = {"Cache-Control": "no-cache", "ETag": etag}
    if request.headers.get("if-none-match") == etag:
        return Response(status_code=304, headers=headers)
    return Response(content=body, media_type="text/html", headers=headers)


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


# Pre-serialized list bytes, keyed by the exact library fingerprint
# (trigger-maintained version) + filters: repeat refreshes/searches
# skip the DB scan + serialization, and If-None-Match turns an
# unchanged library into a 304 the client answers from its last copy.
_LIST_RESPONSE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=16, ttl_seconds=300.0)


def _etag_for(key: tuple) -> str:
    # Weak validator: the same payload may be served identity or gzip.
    digest = hashlib.sha256(repr(key).encode("utf-8")).hexdigest()[:32]
    return f'W/"{digest}"'


def _if_none_match(request: Request | None, etag: str) -> bool:
    if request is None:
        return False
    header = request.headers.get("if-none-match") or ""
    for candidate in header.split(","):
        candidate = candidate.strip()
        if candidate == "*" or candidate.removeprefix("W/") == etag.removeprefix("W/"):
            return True
    return False


def _conditional_headers(etag: str) -> dict[str, str]:
    return {"ETag": etag, "Cache-Control": "private, no-cache"}


@app.get("/api/trails")
def api_list_trails(
    request: Request = None,  # type: ignore[assignment]  # injected by FastAPI; None in direct calls
    q: str | None = Query(default=None),
    country: str | None = Query(default=None),
    state: str | None = Query(default=None),
    source: str | None = Query(default=None),
) -> Response:
    cache_key = (get_library_fingerprint(), q, country, state, source)
    etag = _etag_for(("list",) + cache_key)
    if _if_none_match(request, etag):
        return Response(status_code=304, headers=_conditional_headers(etag))
    cached = _LIST_RESPONSE_CACHE.get(cache_key)
    if cached is None:
        trails = list_trails(
            q=q, country=country, state=state, source=source, column_set="list"
        )
        cached = json.dumps(
            {"count": len(trails), "trails": trails}, separators=(",", ":")
        ).encode("utf-8")
        _LIST_RESPONSE_CACHE[cache_key] = cached
    return Response(
        content=cached, media_type="application/json",
        headers=_conditional_headers(etag),
    )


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
    request: Request = None,  # type: ignore[assignment]  # injected by FastAPI; None in direct calls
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
    if bbox is None:
        effective_zoom = (
            min(float(zoom), LIBRARY_GEO_UNSCOPED_MAX_ZOOM)
            if zoom is not None
            else LIBRARY_GEO_UNSCOPED_MAX_ZOOM
        )
    fingerprint = get_library_fingerprint()
    cache_key = (
        fingerprint, q, country, state, source,
        tuple(round(v, 5) for v in bbox) if bbox else None,
        round(effective_zoom, 2) if effective_zoom is not None else None,
    )
    etag = _etag_for(("geojson",) + cache_key)
    if _if_none_match(request, etag):
        return Response(status_code=304, headers=_conditional_headers(etag))
    cached = _GEOJSON_RESPONSE_CACHE.get(cache_key)
    if cached is not None:
        return Response(
            content=cached, media_type="application/json",
            headers=_conditional_headers(etag),
        )
    total = count_trails(q=q, country=country, state=state, source=source, bbox=bbox)
    cap = LIBRARY_GEO_VIEWPORT_CAP if bbox is not None else None
    center = None
    if bbox is not None and total > cap:
        center = ((bbox[0] + bbox[1]) / 2.0, (bbox[2] + bbox[3]) / 2.0)
    trails = list_trails(
        q=q, country=country, state=state, source=source,
        bbox=bbox, limit=cap, order_center=center, column_set="geo",
    )
    tolerance = tolerance_for_zoom(effective_zoom)
    point_features: list[dict[str, Any]] = []
    line_features: list[dict[str, Any]] = []
    for t in trails:
        # Slim props (audited consumers): paint needs the device/pin flag,
        # labels need name, selection/filtering need id. Popup/hover
        # stats (country/state/distance/elevation/route_type/difficulty/
        # activities/gpx_date/start) resolve client-side from the list
        # payload, which is a superset of the rendered (filtered) ids.
        src_low = str(t["source"] or "").lower()
        device = {"device": 1} if src_low.startswith("device") else {}
        is_pin = src_low == "pin"
        if is_pin:
            point_features.append({
                "type": "Feature", "id": t["id"],
                "geometry": {"type": "Point",
                             "coordinates": [t["center_lon"], t["center_lat"]]},
                "properties": {"id": t["id"], "name": t["name"], "pin": 1},
            })
            continue
        point_features.append({
            "type": "Feature", "id": t["id"],
            "geometry": {"type": "Point",
                         "coordinates": [t["center_lon"], t["center_lat"]]},
            "properties": {"id": t["id"], **device},
        })
        line_features.append({
            "type": "Feature", "id": t["id"],
            "geometry": simplify_geojson(t["geojson"], tolerance),
            "properties": {"id": t["id"], "name": t["name"], **device},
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
    return Response(
        content=body, media_type="application/json",
        headers=_conditional_headers(etag),
    )


@app.get("/api/trails/{trail_id}")
def api_get_trail(trail_id: int) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=True)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    return trail


# Profile/editable extraction caches keyed by (path, mtime_ns, size):
# re-parsing a 20k-point GPX cost 0.35-1.2 s on EVERY drawer/editor
# open. Any file rewrite (enrich, re-ingest) changes mtime/size and
# misses cleanly. Bounded; a miss only means "recompute".
_PROFILE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=64, ttl_seconds=None)
_EDITABLE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=32, ttl_seconds=None)


def _file_stat_key(path: Path) -> tuple[str, int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (str(path), st.st_mtime_ns, st.st_size)


def _pace_settings_key(settings: AppSettings) -> tuple:
    """The settings fields extract_elevation_profile reads for its
    duration estimates; part of the profile cache key so a pace change
    in Settings never serves stale estimates."""
    return (
        settings.hike_pace_mph, settings.hike_climb_ft_per_hr,
        settings.bike_pace_mph, settings.bike_climb_ft_per_hr,
        settings.horse_pace_mph, settings.ohv_pace_mph,
        settings.ski_pace_mph,
    )


@app.get("/api/trails/{trail_id}/profile")
def api_get_trail_profile(trail_id: int) -> dict[str, Any]:
    from app.gpx_utils import extract_elevation_profile

    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    stat_key = _file_stat_key(path)
    if stat_key is None:
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    settings = load_settings()
    cache_key = (
        stat_key, _pace_settings_key(settings),
        trail["name"], trail.get("source") or "", trail.get("notes") or "",
    )
    prof = _PROFILE_CACHE.get(cache_key)
    if prof is None:
        prof = extract_elevation_profile(
            path.read_bytes(),
            settings=settings,
            trail_name=trail["name"],
            source=trail.get("source") or "",
            notes=trail.get("notes") or "",
        )
        _PROFILE_CACHE[cache_key] = prof
    return {"trail_id": trail_id, "name": trail["name"], **prof}


# ---------------------------------------------------------- GPX editor ----
# Editable/save-edit carry through per-point HR (gpxtpx:hr), waypoint
# ele/desc/sym, track name/desc, and multi-track structure (segments are
# tagged with segment_track_indexes, parallel to segments; tracks holds
# the per-track name/desc aligned by that index). Anything the editor
# still cannot represent is disclosed in dropped_data_warnings instead
# of being dropped silently.


def _local_tag(elem: Any) -> str:
    tag = getattr(elem, "tag", "")
    return tag.split("}")[-1] if isinstance(tag, str) else ""


def _point_hr_and_dropped_tags(pt: Any) -> tuple[float | None, set[str]]:
    """Heart rate from point extensions + names of extension data the
    editor does not carry (cadence, temperature, power, ...)."""
    hr: float | None = None
    dropped: set[str] = set()
    for ext in getattr(pt, "extensions", []) or []:
        for el in ext.iter() if hasattr(ext, "iter") else [ext]:
            tag = _local_tag(el)
            low = tag.lower()
            if low in ("hr", "heartrate"):
                if hr is None and el.text:
                    try:
                        hr = float(el.text)
                    except ValueError:
                        hr = None
            elif low not in ("trackpointextension", "extensions"):
                dropped.add(tag)
    return hr, dropped


def _downsample_indices(
    latlons: list[tuple[float, float]], cap: int = EDITABLE_MAX_POINTS_PER_SEGMENT
) -> list[int]:
    """Indices of at most ``cap`` points, chosen shape-aware.

    Priority-split Douglas-Peucker: repeatedly keep the point with the
    largest perpendicular deviation from its chord, until the cap is
    reached — switchback apexes and other high-deviation vertices
    survive exactly, unlike the old uniform stride (and unlike
    app.geometry.simplify_line, whose radial prefilter can drop the
    exact apex vertex before DP sees it). If the shape needs far
    fewer than ``cap`` vertices (e.g. a straight segment), the remaining budget is
    filled with evenly spaced points so elevation/time/HR density along
    the segment is not thrown away either. Endpoints always kept.
    """
    import heapq
    import math

    n = len(latlons)
    if n <= cap:
        return list(range(n))

    # Candidate pool: original indices considered by the DP splits.
    # Very large segments are pre-reduced with an O(n) radial pass
    # (keep a point only once it is path_length/6000 from the last kept
    # one, so at most ~6000 candidates survive) to bound the DP split
    # scans; exact apex vertices are guaranteed at/below that size and
    # approximated within the radial spacing above it.
    candidates = list(range(n))
    if n > 12_000:
        path_len = sum(
            math.hypot(latlons[i][0] - latlons[i - 1][0],
                       latlons[i][1] - latlons[i - 1][1])
            for i in range(1, n)
        )
        if path_len > 0:
            spacing_sq = (path_len / 6_000) ** 2
            reduced = [0]
            last_lat, last_lon = latlons[0]
            for i in range(1, n - 1):
                lat, lon = latlons[i]
                if (lat - last_lat) ** 2 + (lon - last_lon) ** 2 > spacing_sq:
                    reduced.append(i)
                    last_lat, last_lon = lat, lon
            reduced.append(n - 1)
            if cap < len(reduced) < n:
                candidates = reduced

    xs = [latlons[i][1] for i in candidates]
    ys = [latlons[i][0] for i in candidates]
    m = len(candidates)

    def _argmax_dev(lo: int, hi: int) -> tuple[int, float]:
        ax, ay = xs[lo], ys[lo]
        bx, by = xs[hi], ys[hi]
        dx, dy = bx - ax, by - ay
        seg_len_sq = dx * dx + dy * dy
        best_i, best_d = -1, 0.0
        for i in range(lo + 1, hi):
            px, py = xs[i], ys[i]
            if seg_len_sq == 0:
                d = (px - ax) ** 2 + (py - ay) ** 2
            else:
                t = ((px - ax) * dx + (py - ay) * dy) / seg_len_sq
                t = max(0.0, min(1.0, t))
                cx, cy = ax + t * dx, ay + t * dy
                d = (px - cx) ** 2 + (py - cy) ** 2
            if d > best_d:
                best_d, best_i = d, i
        return best_i, best_d

    chosen_pos = {0, m - 1}
    first_i, first_d = _argmax_dev(0, m - 1)
    heap: list[tuple[float, int, int, int]] = [(-first_d, 0, m - 1, first_i)]
    while heap and len(chosen_pos) < cap:
        neg_d, lo, hi, i = heapq.heappop(heap)
        if i < 0 or neg_d == 0.0:
            break  # remaining points are collinear with their chords
        chosen_pos.add(i)
        for a, b in ((lo, i), (i, hi)):
            if b > a + 1:
                j, d = _argmax_dev(a, b)
                if j >= 0 and d > 0:
                    heapq.heappush(heap, (-d, a, b, j))

    chosen = {candidates[pos] for pos in chosen_pos}
    chosen.add(0)
    chosen.add(n - 1)
    if len(chosen) < cap:
        for i in range(cap):
            if len(chosen) >= cap:
                break
            chosen.add(round(i * (n - 1) / (cap - 1)))
    return sorted(chosen)


def _restamp_segment_times(times: list[Any]) -> list[Any]:
    """Guarantee strictly increasing timestamps within a saved segment.

    Already-monotonic times pass through untouched. Non-monotonic times
    (a reversed segment whose timestamps travelled with the points, an
    out-and-back splice, ...) are re-stamped from the earliest original
    time, preserving the total duration (sum of the original leg
    durations) and the spacing pattern in traversal order — for a
    reversed segment that is the original spacing reversed, so the leg
    that took longest still takes longest. Missing times are
    interpolated between timed neighbours (extrapolated at the ends);
    a segment with fewer than two timed points keeps no times at all
    rather than inventing a schedule around a single stamp.
    """
    from datetime import timedelta

    n = len(times)
    known = [(i, t) for i, t in enumerate(times) if t is not None]
    if len(known) < 2:
        return [None] * n
    if len(known) == n and all(times[i] > times[i - 1] for i in range(1, n)):
        return list(times)
    # Fill gaps by index-space interpolation/extrapolation first, so the
    # re-stamp below sees a complete series.
    filled: list[Any] = [None] * n
    for i, t in known:
        filled[i] = t
    for (i0, t0), (i1, t1) in zip(known, known[1:]):
        span = (t1 - t0).total_seconds()
        for i in range(i0 + 1, i1):
            filled[i] = t0 + timedelta(seconds=span * (i - i0) / (i1 - i0))
    first_i, first_t = known[0]
    if first_i > 0:
        next_i, next_t = known[1]
        per = (next_t - first_t).total_seconds() / max(1, next_i - first_i)
        for i in range(first_i):
            filled[i] = first_t - timedelta(seconds=per * (first_i - i))
    last_i, last_t = known[-1]
    if last_i < n - 1:
        prev_i, prev_t = known[-2]
        per = (last_t - prev_t).total_seconds() / max(1, last_i - prev_i)
        for i in range(last_i + 1, n):
            filled[i] = last_t + timedelta(seconds=per * (i - last_i))
    if all(filled[i] > filled[i - 1] for i in range(1, n)):
        return filled
    intervals = [
        abs((filled[i] - filled[i - 1]).total_seconds()) for i in range(1, n)
    ]
    total = sum(intervals)
    start = min(filled)
    if total <= 0:
        return [start + timedelta(seconds=i) for i in range(n)]
    # Floor zero/tiny legs so the result is strictly increasing, then
    # rescale so the total duration is preserved exactly.
    floor = min(1.0, total / (2.0 * (n - 1)))
    intervals = [max(iv, floor) for iv in intervals]
    scale = total / sum(intervals)
    out = [start]
    elapsed = 0.0
    for iv in intervals:
        elapsed += iv * scale
        out.append(start + timedelta(seconds=elapsed))
    return out


@app.get("/api/trails/{trail_id}/editable")
def api_get_editable_trail(trail_id: int) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    path = Path(trail["file_path"])
    stat_key = _file_stat_key(path)
    if stat_key is None:
        raise HTTPException(status_code=404, detail="GPX file missing on disk")
    # Payload also carries DB-row fields (name/filename/country/...),
    # so they join the file stat in the key.
    cache_key = (
        stat_key, trail_id, trail["name"], trail["filename"],
        trail["country"], trail["state"], trail.get("gpx_date") or "",
    )
    cached = _EDITABLE_CACHE.get(cache_key)
    if cached is not None:
        return cached
    payload = _build_editable_payload(trail_id, trail, path)
    _EDITABLE_CACHE[cache_key] = payload
    return payload


def _build_editable_payload(
    trail_id: int, trail: dict[str, Any], path: Path
) -> dict[str, Any]:
    import gpxpy

    raw = path.read_bytes()
    try:
        text = raw.decode("utf-8-sig")
    except UnicodeDecodeError:
        text = raw.decode("latin-1")
    gpx = gpxpy.parse(text)

    segments: list[list[dict[str, Any]]] = []
    segment_origins: list[str] = []
    segment_track_indexes: list[int] = []
    tracks: list[dict[str, Any]] = []
    warnings: list[str] = []
    dropped_ext_tags: set[str] = set()
    original_point_count = 0
    downsampled = False
    short_segments = 0
    point_extra_fields = False

    def _warn(msg: str) -> None:
        if msg not in warnings:
            warnings.append(msg)

    def _point_dict(p: Any) -> dict[str, Any]:
        nonlocal point_extra_fields
        hr, dropped = _point_hr_and_dropped_tags(p)
        dropped_ext_tags.update(dropped)
        if any(
            getattr(p, attr, None)
            for attr in ("name", "comment", "description", "symbol", "type", "speed")
        ):
            point_extra_fields = True
        return {
            "lat": round(p.latitude, 6),
            "lon": round(p.longitude, 6),
            "ele": round(p.elevation, 1) if p.elevation is not None else None,
            "time": p.time.isoformat() if p.time is not None else None,
            "hr": int(hr) if hr is not None and float(hr).is_integer() else hr,
        }

    def _add_segment(points: list[Any], origin: str, track_index: int) -> None:
        nonlocal original_point_count, downsampled
        original_point_count += len(points)
        # Dropped-data disclosure scans every point, not just the kept
        # vertices, so extension data on downsampled-away points is
        # still reported.
        for p in points:
            if getattr(p, "extensions", None):
                dropped_ext_tags.update(_point_hr_and_dropped_tags(p)[1])
        idx = _downsample_indices([(p.latitude, p.longitude) for p in points])
        if len(idx) < len(points):
            downsampled = True
        segments.append([_point_dict(points[i]) for i in idx])
        segment_origins.append(origin)
        segment_track_indexes.append(track_index)

    def _segment_origin(seg: Any) -> str:
        origin = "original"
        for ext in seg.extensions or []:
            tag = _local_tag(ext)
            if tag == "trail_origin" and ext.text:
                val = ext.text.strip().lower()
                if val in ("original", "modified", "added", "connector"):
                    origin = val
            elif tag:
                dropped_ext_tags.add(tag)
        return origin

    for trk in gpx.tracks:
        valid_segs = [seg for seg in trk.segments if len(seg.points) >= 2]
        short_segments += len(trk.segments) - len(valid_segs)
        if not valid_segs:
            if (trk.name or "").strip() or (getattr(trk, "description", None) or "").strip():
                _warn(
                    f"Track '{trk.name or 'unnamed'}' has no editable segment "
                    "and will not be carried through the editor."
                )
            continue
        if any(
            getattr(trk, attr, None)
            for attr in ("type", "comment", "link", "number", "source")
        ) or getattr(trk, "extensions", None):
            _warn(
                "Track metadata beyond name/description (type/comment/link/"
                "extensions) will not be carried through the editor."
            )
        track_index = len(tracks)
        desc = (getattr(trk, "description", None) or "")
        tracks.append({"name": trk.name or "", "desc": desc, "description": desc})
        for seg in valid_segs:
            _add_segment(list(seg.points), _segment_origin(seg), track_index)

    if not segments:
        # Route-only file: each route becomes an editable track.
        for rte in gpx.routes:
            if len(rte.points) < 2:
                short_segments += 1
                continue
            track_index = len(tracks)
            desc = (getattr(rte, "description", None) or "")
            tracks.append({"name": rte.name or "", "desc": desc, "description": desc})
            _add_segment(list(rte.points), "original", track_index)
    elif gpx.routes:
        route_points = sum(len(rte.points) for rte in gpx.routes)
        _warn(
            f"{len(gpx.routes)} route(s) ({route_points} points) alongside "
            "tracks will not be carried through the editor; saving an edit "
            "keeps the tracks only."
        )
    if short_segments:
        _warn(
            f"{short_segments} segment(s) with fewer than 2 points will not "
            "be carried through the editor."
        )
    if dropped_ext_tags:
        _warn(
            "Extension data other than heart rate ("
            + ", ".join(sorted(dropped_ext_tags))
            + ") will not be carried through the editor."
        )
    if point_extra_fields:
        _warn(
            "Per-point name/comment/description/symbol/type/speed fields "
            "will not be carried through the editor."
        )
    if getattr(gpx, "extensions", None):
        _warn("GPX-level extension data will not be carried through the editor.")

    waypoints = []
    for w in gpx.waypoints:
        if (
            getattr(w, "comment", None)
            or getattr(w, "type", None)
            or getattr(w, "extensions", None)
        ):
            _warn(
                "Waypoint comment/type/extension data will not be carried "
                "through the editor (name, elevation, description, symbol "
                "and time are kept)."
            )
        desc = w.description or ""
        waypoints.append(
            {
                "lat": round(w.latitude, 6),
                "lon": round(w.longitude, 6),
                "name": w.name or "Waypoint",
                "sym": w.symbol or "",
                "ele": round(w.elevation, 1) if w.elevation is not None else None,
                "desc": desc,
                "description": desc,
                "time": w.time.isoformat() if w.time is not None else None,
            }
        )

    editable_point_count = sum(len(seg) for seg in segments)
    return {
        "trail_id": trail_id,
        "name": trail["name"],
        "source": trail.get("source") or "",
        "source_id": trail.get("source_id") or "",
        "original_filename": trail["filename"],
        "country": trail["country"],
        "state": trail["state"],
        "gpx_date": trail.get("gpx_date") or "",
        "segments": segments,
        "segment_origins": segment_origins,
        "segment_track_indexes": segment_track_indexes,
        "tracks": tracks,
        "track_name": tracks[0]["name"] if tracks else "",
        "track_desc": tracks[0]["desc"] if tracks else "",
        "waypoints": waypoints,
        "downsampled": downsampled,
        "original_point_count": original_point_count,
        "editable_point_count": editable_point_count,
        "downsample_notice": (
            f"Editor simplified {original_point_count} points to "
            f"{editable_point_count} vertices (max "
            f"{EDITABLE_MAX_POINTS_PER_SEGMENT} per segment, shape-aware "
            "Douglas-Peucker) for responsiveness. "
            "Saving writes the simplified geometry as a new trail; the original file is unchanged."
            if downsampled else ""
        ),
        "dropped_data_warnings": warnings,
    }


@app.post("/api/editor/snap-candidates")
async def api_editor_snap_candidates(req: SnapCandidatesRequest) -> dict[str, Any]:
    """All applicable snap-to candidates for a selected editor range.

    Sources: live OpenStreetMap trails/unnamed trails/roads, cached
    discovered trails (official/regional included), and library trails.
    Identical geometry is deduped (sources merged); ranking is legality,
    then deviation/coverage/confidence. Nothing is applied here — the
    editor previews and the user confirms.
    """
    import math as _math

    from app.database import list_trails_in_bbox, query_discovered_in_bbox
    from app.http_client import _post_overpass
    from app.snap_candidates import (
        geojson_raw_candidates,
        osm_raw_candidates,
        rank_snap_candidates,
    )

    selection = [(p.lat, p.lon, p.ele) for p in req.points]
    lats = [p[0] for p in selection]
    lons = [p[1] for p in selection]
    pad_lat = 0.0025
    pad_lon = 0.0025 / max(0.15, _math.cos(_math.radians(sum(lats) / len(lats))))
    south, north = min(lats) - pad_lat, max(lats) + pad_lat
    west, east = min(lons) - pad_lon, max(lons) + pad_lon
    raw: list[dict[str, Any]] = []
    source_notes: list[str] = []

    # Live OSM (skip when the selection spans too much area to query sanely).
    if (north - south) * (east - west) <= 0.05:
        highways = ("path|track|bridleway|footway|cycleway|steps|residential|"
                    "unclassified|tertiary|living_street|service|pedestrian")
        if req.allow_highways:
            highways += "|primary|secondary|primary_link|secondary_link|tertiary_link"
        bb = f"{south:.5f},{west:.5f},{north:.5f},{east:.5f}"
        query = (f'[out:json][timeout:20];way["highway"~"^({highways})$"]'
                 f'["access"!~"^(private|no)$"]({bb});out geom;')
        try:
            elements = await _post_overpass(query, timeout=25.0)
            raw.extend(osm_raw_candidates(elements, req.activity, req.allow_highways))
        except Exception:
            source_notes.append("OpenStreetMap lookup failed — showing cached/library candidates only.")
    else:
        source_notes.append("Selection too large for a live OpenStreetMap lookup — showing cached/library candidates only.")

    def _cached_and_library() -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        discovered = query_discovered_in_bbox(
            south, north, west, east, limit=300, include_unnamed=True)
        found.extend(geojson_raw_candidates(discovered, "Discovered trails"))
        library = [
            t for t in list_trails_in_bbox(south, north, west, east, limit=200)
            if t["id"] != req.trail_id
            and (t.get("source") or "") not in ("planned_trip", "connector")
        ]
        for t in library:
            t["source_label"] = "My Library"
        found.extend(geojson_raw_candidates(library, "My Library", confidence=0.8))
        return found

    try:
        raw.extend(await asyncio.get_running_loop().run_in_executor(
            get_worker_pool(), _cached_and_library))
    except Exception:
        source_notes.append("Cached/library candidate lookup failed.")

    candidates = rank_snap_candidates(selection, raw)
    return {"candidates": candidates, "source_notes": source_notes,
            "considered": len(raw)}


@app.post("/api/trails/{trail_id}/save-edit")
async def api_save_edited_trail(trail_id: int, req: SaveEditedTrailRequest) -> dict[str, Any]:
    import asyncio
    import xml.etree.ElementTree as ET
    import gpxpy.gpx
    from app.formats import _parse_time
    from app.geocoder import sanitize_fs_name

    orig = get_trail_by_id(trail_id, include_geojson=False)
    if not orig:
        raise HTTPException(status_code=404, detail="Original trail not found")

    clean_new = sanitize_fs_name(req.new_name, "").strip()
    if req.mode == "overwrite":
        # Save keeps the trail's identity and name unless a different
        # name was typed (rename in place; filename/path unchanged).
        clean_new = clean_new or orig["name"]
    elif not clean_new:
        raise HTTPException(status_code=400, detail="Please provide a valid new trail name.")

    orig_stem = Path(orig["filename"]).stem.strip().lower()
    if req.mode == "as_new" and (
        clean_new.lower() == orig_stem or f"{clean_new.lower()}.gpx" == orig["filename"].lower()
    ):
        raise HTTPException(
            status_code=400,
            detail="Cannot save under the same filename as the original downloaded trail. Please choose a different name.",
        )

    if len(req.segments) > MAX_EDIT_SEGMENTS:
        raise HTTPException(status_code=413, detail=f"Too many segments (limit {MAX_EDIT_SEGMENTS}).")
    if len(req.tracks) > MAX_EDIT_SEGMENTS:
        raise HTTPException(status_code=413, detail=f"Too many tracks (limit {MAX_EDIT_SEGMENTS}).")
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
    for ti in req.segment_track_indexes:
        if ti < 0 or ti > MAX_EDIT_SEGMENTS:
            raise HTTPException(status_code=400, detail=f"Invalid track index {ti}.")

    # (segment, origin, track_index); absent track indexes (older
    # clients) put every segment in one track, as before.
    valid_entries = [
        (
            seg,
            req.segment_origins[idx] if idx < len(req.segment_origins) else "original",
            req.segment_track_indexes[idx] if idx < len(req.segment_track_indexes) else 0,
        )
        for idx, seg in enumerate(req.segments)
        if len(seg) >= 2
    ]
    if not valid_entries:
        raise HTTPException(status_code=400, detail="Trail must contain at least one segment with 2 or more points.")

    settings = load_settings()

    def _build_and_save() -> dict[str, Any]:
        """GPX XML build + elevation enrich + ingest, all off the event
        loop (run in the worker pool by the handler below). Building
        50k-point XML and DEM enrichment must never stall the API."""
        counts_origin = {"original": 0, "modified": 0, "added": 0, "connector": 0}
        gpx = gpxpy.gpx.GPX()
        gpx.creator = "FindTrails (GPX Editor)"
        gpx.name = clean_new
        if any(pt.hr is not None for seg, _o, _t in valid_entries for pt in seg):
            gpx.nsmap["gpxtpx"] = _GPXTPX_NS

        # Group segments by track, preserving payload order within each
        # track and numeric track order overall.
        track_indexes = sorted({ti for _s, _o, ti in valid_entries})
        segment_points: list[Any] = []
        for pos, ti in enumerate(track_indexes):
            meta = req.tracks[ti] if ti < len(req.tracks) else None
            meta_name = (meta.name or "").strip() if meta else ""
            if meta_name:
                track_name = meta_name
            elif pos == 0 and (req.track_name or "").strip():
                track_name = (req.track_name or "").strip()
            elif len(track_indexes) == 1:
                track_name = clean_new
            else:
                track_name = f"{clean_new} {pos + 1}"
            track_desc = ""
            if meta:
                track_desc = (meta.desc or meta.description or "").strip()
            if not track_desc and pos == 0:
                track_desc = (req.track_desc or "").strip()
            track = gpxpy.gpx.GPXTrack(name=track_name)
            if track_desc:
                track.description = track_desc
            gpx.tracks.append(track)
            for seg, raw_origin, seg_ti in valid_entries:
                if seg_ti != ti:
                    continue
                origin = raw_origin if raw_origin in counts_origin else "original"
                counts_origin[origin] += 1
                gseg = gpxpy.gpx.GPXTrackSegment()
                ext_el = ET.Element("trail_origin")
                ext_el.text = origin
                gseg.extensions.append(ext_el)
                # Backend safety net: strictly increasing times even if
                # the client reversed/spliced segments without restamping.
                whens = _restamp_segment_times(
                    [_parse_time(pt.time) if pt.time else None for pt in seg]
                )
                for pt, when in zip(seg, whens):
                    gpt = gpxpy.gpx.GPXTrackPoint(
                        latitude=float(pt.lat),
                        longitude=float(pt.lon),
                        elevation=float(pt.ele) if pt.ele is not None else None,
                        time=when,
                    )
                    if pt.hr is not None:
                        wrapper = ET.Element("gpxtpx:TrackPointExtension")
                        hr_el = ET.SubElement(wrapper, "gpxtpx:hr")
                        hr_el.text = (
                            str(int(pt.hr)) if float(pt.hr).is_integer() else str(pt.hr)
                        )
                        gpt.extensions.append(wrapper)
                    gseg.points.append(gpt)
                    segment_points.append(gpt)
                track.segments.append(gseg)

        conn_part = (
            f", {counts_origin['connector']} connector"
            if counts_origin["connector"]
            else ""
        )
        gpx.description = (req.description or "").strip() or (
            f"Edited GPX (base: {orig['filename']}) — "
            f"{counts_origin['original']} original, {counts_origin['modified']} modified, "
            f"{counts_origin['added']} added{conn_part} segment(s)"
        )

        if req.mode == "as_new":
            # Origin attribution: DB row (via ingest parsing this block)
            # + GPX extension, so original <-> copy stay pairable after
            # rename/reimport. Inherit the root uid if the original was
            # itself an edited copy.
            from app.database import get_trail_origin
            from app.trail_origin import (
                build_origin_extension, geometry_hash, make_origin_record)
            parent_origin = get_trail_origin(trail_id) or {}
            orig_geom_hash = ""
            try:
                import gpxpy as _gpxpy2
                _orig_gpx = _gpxpy2.parse(
                    Path(orig["file_path"]).read_text(encoding="utf-8-sig"))
                orig_geom_hash = geometry_hash([
                    [(pt.latitude, pt.longitude) for pt in seg.points]
                    for trk in _orig_gpx.tracks for seg in trk.segments])
            except Exception:
                pass
            gpx.extensions.append(build_origin_extension(make_origin_record(
                origin_name=orig["name"], origin_filename=orig["filename"],
                origin_sha256=orig.get("sha256") or "",
                origin_geometry_hash=orig_geom_hash,
                edit_summary=gpx.description or "",
                uid=parent_origin.get("uid") or "")))

        for wp in req.waypoints:
            gpx.waypoints.append(
                gpxpy.gpx.GPXWaypoint(
                    latitude=float(wp.lat),
                    longitude=float(wp.lon),
                    elevation=float(wp.ele) if wp.ele is not None else None,
                    time=_parse_time(wp.time) if wp.time else None,
                    name=wp.name.strip() or "Waypoint",
                    description=(wp.desc or wp.description or "").strip() or None,
                    symbol=wp.sym.strip() or None,
                )
            )

        # Elevation: honor enrich_elevation exactly. True fills only the
        # holes (existing elevations are never overwritten) by enriching
        # an elevation-stripped copy and merging DEM values into the
        # missing points — enrich_gpx_elevation alone no-ops when >=50%
        # of points already have elevation, which would leave partial
        # holes unfilled. False makes no DEM call at all (ingest's own
        # auto-enrich is suppressed below for the same reason).
        total_pts = len(segment_points)
        missing_before = sum(1 for p in segment_points if p.elevation is None)
        elevation_filled = 0
        if req.enrich_elevation and missing_before:
            try:
                stripped = gpxpy.gpx.GPX()
                stripped.creator = "FindTrails (GPX Editor)"
                for trk in gpx.tracks:
                    s_trk = gpxpy.gpx.GPXTrack(name=trk.name)
                    stripped.tracks.append(s_trk)
                    for seg in trk.segments:
                        s_seg = gpxpy.gpx.GPXTrackSegment()
                        s_trk.segments.append(s_seg)
                        for p in seg.points:
                            s_seg.points.append(
                                gpxpy.gpx.GPXTrackPoint(
                                    latitude=p.latitude, longitude=p.longitude
                                )
                            )
                enriched_bytes, was_enriched = enrich_gpx_elevation(
                    stripped.to_xml().encode("utf-8")
                )
                if was_enriched:
                    import gpxpy as _gpxpy

                    enriched = _gpxpy.parse(enriched_bytes.decode("utf-8-sig"))
                    enriched_eles = [
                        p.elevation
                        for trk in enriched.tracks
                        for seg in trk.segments
                        for p in seg.points
                    ]
                    if len(enriched_eles) == total_pts:
                        for p, ele in zip(segment_points, enriched_eles):
                            if p.elevation is None and ele is not None:
                                p.elevation = float(ele)
            except Exception:
                pass  # DEM failure leaves holes; reported below, not fatal.
        elevation_missing = sum(1 for p in segment_points if p.elevation is None)
        elevation_filled = missing_before - elevation_missing
        elevation_warning = ""
        if elevation_missing:
            if req.enrich_elevation:
                elevation_warning = (
                    f"Elevation is missing for {elevation_missing} of {total_pts} "
                    "points; elevation data could not fill every hole."
                )
            else:
                elevation_warning = (
                    f"Elevation is missing for {elevation_missing} of {total_pts} "
                    "points (elevation enrichment was off)."
                )

        xml_bytes = gpx.to_xml().encode("utf-8")

        # ingest_gpx_bytes auto-enriches flat/no-elevation GPX with no
        # opt-out, which would override the user's enrich_elevation
        # choice (and double-call the DEM after the fill above).
        # Suppress it for this thread only during the editor ingest;
        # concurrent imports on other threads delegate to the original.
        import app.organizer as organizer_module

        with _EDITOR_INGEST_LOCK:
            original_enrich = organizer_module.enrich_gpx_elevation_detailed
            editor_thread = threading.get_ident()

            def _editor_scoped_enrich(data: bytes, _orig: Any = original_enrich,
                                      _tid: int = editor_thread) -> tuple[bytes, bool, int, int]:
                if threading.get_ident() == _tid:
                    return data, False, 0, 0
                return _orig(data)

            organizer_module.enrich_gpx_elevation_detailed = _editor_scoped_enrich
            try:
                if req.mode == "overwrite":
                    from app.organizer import replace_trail_gpx_bytes

                    res = replace_trail_gpx_bytes(
                        trail_id, xml_bytes, override_name=clean_new
                    )
                else:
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
            finally:
                organizer_module.enrich_gpx_elevation_detailed = original_enrich
        result = res.to_dict()
        result["enrich_elevation"] = bool(req.enrich_elevation)
        result["elevation_filled"] = elevation_filled
        result["elevation_missing"] = elevation_missing
        result["elevation_warning"] = elevation_warning
        result["warning"] = elevation_warning
        return result

    loop = asyncio.get_running_loop()
    result = await loop.run_in_executor(get_worker_pool(), _build_and_save)
    if result["status"] not in ("imported", "updated"):
        raise HTTPException(status_code=400, detail=result["message"])
    result["save_mode"] = "updated" if req.mode == "overwrite" else "created"
    if req.mode == "as_new" and result.get("trail", {}).get("id"):
        from app.database import get_trail_origin
        result["origin"] = get_trail_origin(int(result["trail"]["id"]))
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
        from urllib.parse import quote

        raw = path.read_bytes()
        warnings = export_warnings(raw, chosen)
        out_name = f"{stem}.{chosen}"
        ascii_fallback = "".join(
            c if 32 <= ord(c) < 127 and c not in ('"', "\\", "\r", "\n") else "_"
            for c in out_name
        ) or f"trail.{chosen}"
        encoded_utf8 = quote(out_name, safe="")
        headers = {
            "Content-Disposition": (
                f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'
            )
        }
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

    from app.trips import flatten_gpx_for_external_export

    raw_gpx = path.read_bytes()
    flat_gpx = flatten_gpx_for_external_export(raw_gpx)
    if flat_gpx != raw_gpx:
        from urllib.parse import quote

        out_name = trail["filename"]
        ascii_fallback = "".join(
            c if 32 <= ord(c) < 127 and c not in ('"', "\\", "\r", "\n") else "_"
            for c in out_name
        ) or "trail.gpx"
        encoded_utf8 = quote(out_name, safe="")
        return Response(
            content=flat_gpx,
            media_type="application/gpx+xml",
            headers={
                "Content-Disposition": (
                    f'attachment; filename="{ascii_fallback}"; filename*=UTF-8\'\'{encoded_utf8}'
                )
            },
        )
    return FileResponse(
        path=str(path),
        media_type="application/gpx+xml",
        filename=trail["filename"],
    )


class ExportZipRequest(BaseModel):
    # No 500 cap: the send picker Select All is uncapped, and the zip is
    # streamed from a temp file (below), so library size is not a RAM
    # problem. A generous sanity bound still rejects absurd payloads.
    trail_ids: list[int] = Field(..., min_length=1, max_length=100_000)
    fmt: str | None = Field(default=None)


@app.post("/api/trails/export-zip")
def api_export_trails_zip(req: ExportZipRequest) -> Response:
    import tempfile
    import zipfile

    from starlette.background import BackgroundTask

    from app.formats import export_gpx_as_geojson, export_gpx_as_kml

    chosen = (req.fmt or load_settings().preferred_export_format or "gpx").lower().strip()
    if chosen not in ("gpx", "kml", "geojson"):
        raise HTTPException(status_code=400, detail="Format must be gpx, kml, or geojson")

    seen_ids: set[int] = set()
    ordered_ids: list[int] = []
    for tid in req.trail_ids:
        if tid not in seen_ids:
            seen_ids.add(tid)
            ordered_ids.append(tid)

    # Stream into a temp file instead of accumulating the whole archive
    # in RAM; explicit compresslevel=1 (GPX text — default level 6 is
    # the same default-compression trap as gzip-9, for ~0% size gain).
    fd, tmp_name = tempfile.mkstemp(prefix="findtrails-export-", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    used_names: set[str] = set()
    exported_count = 0
    try:
        with zipfile.ZipFile(
            tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as zf:
            trails_by_id = get_trails_by_ids(ordered_ids, include_geojson=False)
            for tid in ordered_ids:
                trail = trails_by_id.get(tid)
                if not trail:
                    continue
                path = Path(trail["file_path"])
                if not path.exists():
                    continue

                stem = Path(trail["filename"]).stem or f"trail_{tid}"
                safe_stem = "".join(c if c.isalnum() or c in " ._-()" else "_" for c in stem).strip() or f"trail_{tid}"
                ext = chosen
                arc_name = f"{safe_stem}.{ext}"
                n = 2
                while arc_name.lower() in used_names:
                    arc_name = f"{safe_stem} ({n}).{ext}"
                    n += 1
                used_names.add(arc_name.lower())

                if chosen == "gpx":
                    from app.trips import flatten_gpx_for_external_export

                    raw = path.read_bytes()
                    flat = flatten_gpx_for_external_export(raw)
                    if flat != raw:
                        zf.writestr(arc_name, flat)
                    else:
                        zf.write(path, arc_name)  # streamed from disk, never fully read
                else:
                    raw = path.read_bytes()
                    payload = (
                        export_gpx_as_kml(raw, trail["name"])
                        if chosen == "kml"
                        else export_gpx_as_geojson(raw, trail["name"])
                    )
                    if isinstance(payload, str):
                        payload = payload.encode("utf-8")
                    zf.writestr(arc_name, payload)
                exported_count += 1
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise

    if exported_count == 0:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="No matching trail files found on disk")

    archive_name = f"findtrails-export-{exported_count}-trails.zip"
    return FileResponse(
        path=str(tmp_path),
        media_type="application/zip",
        filename=archive_name,
        headers={"X-FindTrails-Export-Count": str(exported_count)},
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )


@app.post("/api/library/reveal")
def api_reveal_library_folder() -> dict[str, str]:
    trails_dir = Path(load_settings().trails_dir).expanduser().resolve()
    trails_dir.mkdir(parents=True, exist_ok=True)
    if sys.platform == "win32":
        subprocess.Popen(["explorer", os.path.normpath(str(trails_dir))])
    elif sys.platform == "darwin":
        subprocess.Popen(["open", str(trails_dir)])
    else:
        subprocess.Popen(["xdg-open", str(trails_dir)])
    return {"status": "ok", "path": str(trails_dir)}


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
        src_id = str(lt.get("source_id") or "").lower()
        if src == "strava_activity" or (src == "strava" and src_id.startswith("activit")):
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


@app.get("/api/devices/courses")
def api_device_courses(root_dir: str | None = Query(default=None)) -> dict[str, Any]:
    """Courses on the device + count vs model limit + library match."""
    from app.device_courses import list_device_courses

    try:
        return list_device_courses(
            root_dir=root_dir,
            limit_override=load_settings().device_course_limit_override,
            library_trails=list_trails(include_geojson=False),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class CourseOffloadRequest(BaseModel):
    file_paths: list[str] = Field(..., min_length=1, max_length=500)
    confirm: bool = False
    import_to_library: bool = True


@app.post("/api/devices/courses/offload")
async def api_offload_device_courses(req: CourseOffloadRequest) -> dict[str, Any]:
    """Offload: verified backup -> library import -> device delete.

    Never deletes without a verified computer copy and explicit
    confirm (enforced in app/device_courses.offload_courses).
    """
    from app.device_courses import offload_courses

    if not req.confirm:
        raise HTTPException(
            status_code=400,
            detail="Offload requires explicit confirmation.")
    loop = asyncio.get_running_loop()
    results = await loop.run_in_executor(
        get_worker_pool(),
        lambda: offload_courses(
            req.file_paths,
            confirm=req.confirm,
            import_to_library=req.import_to_library,
            settings=load_settings(),
        ),
    )
    return {"results": results,
            "offloaded": sum(1 for r in results if r.get("deleted"))}


@app.get("/api/devices/navigator")
def api_device_navigator(root_dir: str | None = Query(default=None)) -> dict[str, Any]:
    """Device Navigator two-pane state + stats header (#17)."""
    from app.device_navigator import navigator_state

    try:
        return navigator_state(
            root_dir=root_dir,
            limit_override=load_settings().device_course_limit_override,
            library_trails=list_trails(include_geojson=False),
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


class NavigatorDeleteRequest(BaseModel):
    file_paths: list[str] = Field(..., min_length=1, max_length=500)
    confirm: bool = False
    copy_first_if_missing: bool = False


@app.post("/api/devices/navigator/delete-check")
async def api_navigator_delete_check(req: NavigatorDeleteRequest) -> dict[str, Any]:
    """Exact-local verdict per device item; deletes nothing."""
    from app.device_navigator import delete_check

    loop = asyncio.get_running_loop()
    results = await loop.run_in_executor(
        get_worker_pool(),
        lambda: delete_check(
            req.file_paths,
            library_trails=list_trails(include_geojson=False)),
    )
    return {"results": results,
            "missing": sum(1 for r in results if not r.get("exact"))}


@app.post("/api/devices/navigator/delete")
async def api_navigator_delete(req: NavigatorDeleteRequest) -> dict[str, Any]:
    """Copy-first delete: exact local copy, or verified copy, then delete."""
    from app.device_navigator import delete_device_items

    if not req.confirm:
        raise HTTPException(
            status_code=400, detail="Delete requires explicit confirmation.")
    loop = asyncio.get_running_loop()
    results = await loop.run_in_executor(
        get_worker_pool(),
        lambda: delete_device_items(
            req.file_paths,
            confirm=req.confirm,
            copy_first_if_missing=req.copy_first_if_missing,
            library_trails=list_trails(include_geojson=False),
            settings=load_settings(),
        ),
    )
    return {"results": results,
            "deleted": sum(1 for r in results if r.get("deleted"))}


# ---- Device groups / trip packs (#24) ----
class DeviceGroupRequest(BaseModel):
    name: str = ""
    notes: str = ""
    start_date: str = ""
    end_date: str = ""
    trail_ids: list[int] = Field(default_factory=list, max_length=500)


class DeviceGroupTrailsRequest(BaseModel):
    trail_ids: list[int] = Field(..., min_length=1, max_length=500)


class DeviceGroupSetMembersRequest(BaseModel):
    trail_ids: list[int] = Field(default_factory=list, max_length=500)


class DeviceGroupMergeRequest(BaseModel):
    target_id: int
    source_ids: list[int] = Field(..., min_length=1, max_length=100)
    name: str = ""
    delete_sources: bool = True


class DeviceGroupMatchRequest(BaseModel):
    trail_ids: list[int] = Field(default_factory=list, max_length=500)


class DeviceGroupOffloadRequest(BaseModel):
    trail_ids: list[int] = Field(..., min_length=1, max_length=500)
    group_id: int | None = None
    name: str = ""
    no_group: bool = False


def _group_or_404(group):
    if group is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    return {"group": group}


@app.get("/api/device-groups")
def api_list_device_groups() -> dict[str, Any]:
    from app.device_groups import list_groups, memberships
    return {"groups": list_groups(), "memberships": memberships()}


@app.post("/api/device-groups")
def api_create_device_group(req: DeviceGroupRequest) -> dict[str, Any]:
    from app.device_groups import create_group
    try:
        return _group_or_404(create_group(
            req.name, req.trail_ids, notes=req.notes,
            start_date=req.start_date, end_date=req.end_date))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.patch("/api/device-groups/{group_id}")
def api_update_device_group(group_id: int,
                            req: DeviceGroupRequest) -> dict[str, Any]:
    from app.device_groups import update_group
    try:
        return _group_or_404(update_group(
            group_id, req.model_dump(exclude_unset=True)))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.delete("/api/device-groups/{group_id}")
def api_delete_device_group(group_id: int) -> dict[str, Any]:
    from app.device_groups import delete_group
    if not delete_group(group_id):
        raise HTTPException(status_code=404, detail="Device group not found")
    return {"ok": True}


@app.post("/api/device-groups/{group_id}/trails")
def api_add_device_group_trails(
        group_id: int, req: DeviceGroupTrailsRequest) -> dict[str, Any]:
    from app.device_groups import add_trails
    return _group_or_404(add_trails(group_id, req.trail_ids))


@app.delete("/api/device-groups/{group_id}/trails/{trail_id}")
def api_remove_device_group_trail(group_id: int,
                                  trail_id: int) -> dict[str, Any]:
    from app.device_groups import remove_trail
    return _group_or_404(remove_trail(group_id, trail_id))


@app.put("/api/device-groups/{group_id}/trails")
def api_set_device_group_trails(
        group_id: int,
        req: DeviceGroupSetMembersRequest) -> dict[str, Any]:
    """Edit group membership: replace with exactly these trails."""
    from app.device_groups import set_members
    return _group_or_404(set_members(group_id, req.trail_ids))


@app.post("/api/device-groups/merge")
def api_merge_device_groups(req: DeviceGroupMergeRequest) -> dict[str, Any]:
    from app.device_groups import merge_groups
    try:
        return _group_or_404(merge_groups(
            req.target_id, req.source_ids, name=req.name,
            delete_sources=req.delete_sources))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))


@app.post("/api/device-groups/match")
def api_match_device_groups(req: DeviceGroupMatchRequest) -> dict[str, Any]:
    """Exact-group recognition: prompt_needed False = re-offload of a
    known group, do not ask for a new name."""
    from app.device_groups import match_groups
    return match_groups(req.trail_ids)


@app.post("/api/device-groups/record-offload")
def api_record_device_group_offload(
        req: DeviceGroupOffloadRequest) -> dict[str, Any]:
    from app.device_groups import record_offload
    return {"group": record_offload(
        req.trail_ids, group_id=req.group_id, name=req.name,
        no_group=req.no_group)}


@app.get("/api/device-groups/{group_id}/load-preview")
def api_device_group_load_preview(
        group_id: int,
        root_dir: str | None = Query(default=None)) -> dict[str, Any]:
    from app.device_courses import list_device_courses
    from app.device_groups import load_preview
    courses = list_device_courses(
        root_dir=root_dir,
        limit_override=load_settings().device_course_limit_override,
        library_trails=list_trails(include_geojson=False))
    capacity = courses.get("capacity") or {}
    preview = load_preview(
        group_id,
        device_count=capacity.get("count", len(courses.get("courses") or [])),
        device_limit=capacity.get("limit"),
        on_device_trail_ids=[c["library_trail_id"]
                             for c in courses.get("courses") or []
                             if c.get("library_trail_id")])
    if preview is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    preview["target_dir"] = courses.get("target_dir") or ""
    return preview


@app.post("/api/device-groups/{group_id}/mark-loaded")
def api_device_group_mark_loaded(group_id: int) -> dict[str, Any]:
    from app.device_groups import get_group, mark_loaded
    if get_group(group_id) is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    mark_loaded(group_id)
    return {"ok": True}


@app.post("/api/device-groups/from-trip/{trip_id}")
def api_device_group_from_trip(trip_id: int) -> dict[str, Any]:
    from app.device_groups import group_from_trip
    return _group_or_404(group_from_trip(trip_id))


@app.post("/api/device-groups/{group_id}/to-trip")
def api_device_group_to_trip(group_id: int) -> dict[str, Any]:
    from app.device_groups import trip_from_group
    trip = trip_from_group(group_id)
    if trip is None:
        raise HTTPException(status_code=404, detail="Device group not found")
    return {"trip": _format_trip_response(trip)}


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


def _check_course_capacity(
    target_dir: str,
    devices_snapshot: Any,
    adding_names: list[str],
    confirm_over_limit: bool,
) -> dict[str, Any]:
    """Warn/block BEFORE a send would exceed the course limit.

    Overwriting an existing filename does not add a course. Unknown
    count/limit never blocks. Raises 409 (confirm-or-offload) when
    the send would exceed and the user has not confirmed.
    """
    from app.device_courses import (
        capacity_status,
        count_courses_at_target,
        course_limit_for_model,
    )

    count, existing, device_name = count_courses_at_target(
        target_dir, devices=devices_snapshot)
    if count < 0:
        return {"count": None, "limit": None, "state": "unknown",
                "warn": False, "would_exceed": False,
                "message": "Course count could not be checked."}
    adding = sum(1 for n in adding_names if n.lower() not in existing)
    limit, _source = course_limit_for_model(
        device_name, load_settings().device_course_limit_override)
    capacity = capacity_status(count, limit, adding=adding)
    capacity["device_name"] = device_name
    if capacity["would_exceed"] and not confirm_over_limit:
        raise HTTPException(status_code=409, detail={
            "message": capacity["message"],
            "capacity": capacity,
            "confirm_field": "confirm_over_limit",
        })
    return capacity


def _course_payload(
    gpx_bytes: bytes, course_name: str, include_turn_cues: bool
) -> tuple[bytes, list[dict[str, Any]], str]:
    """(bytes to send, cues, note). Cue build failure never blocks a
    send: the original GPX goes instead, with the reason disclosed."""
    if not include_turn_cues:
        return gpx_bytes, [], ""
    from app.course import build_course_gpx

    try:
        data, cues = build_course_gpx(gpx_bytes, course_name, True)
        return data, cues, ""
    except Exception as exc:
        return gpx_bytes, [], f"Turn cues skipped ({exc}); sent original GPX."


def _send_course_bytes(
    gpx_bytes: bytes,
    course_name: str,
    target_dir: str,
    devices_snapshot: Any,
) -> Any:
    """Stage course bytes under a sanitized name and copy to device
    through the existing validated path (.bak rotation, MTP
    fail-closed, detection snapshot reuse)."""
    import tempfile

    from app.share import sanitize_share_filename

    filename = sanitize_share_filename(f"{course_name}.gpx", "course")
    with tempfile.TemporaryDirectory(prefix="findtrails-course-") as tmp:
        staged = Path(tmp) / filename
        staged.write_bytes(gpx_bytes)
        return copy_gpx_to_device(staged, target_dir, devices=devices_snapshot)


def _resolve_device_target(target_dir: str) -> tuple[str, Any]:
    """(target_dir, detection snapshot) or 404. Fail-closed: an
    explicit target is validated by copy_gpx_to_device against the
    detected/confirmed roots; no target means detect or refuse."""
    target_dir = (target_dir or "").strip()
    if target_dir:
        return target_dir, None
    devices = detect_usb_gps_devices() or detect_usb_gps_devices(force_refresh=True)
    if not devices:
        raise HTTPException(
            status_code=404,
            detail="No Garmin USB drive detected. Plug in your watch or use Garmin Connect / Explore.",
        )
    return devices[0]["target_dir"], devices


@app.post("/api/trails/{trail_id}/send-to-usb")
def api_send_to_usb(trail_id: int, req: SendToDeviceRequest) -> dict[str, Any]:
    trail = get_trail_by_id(trail_id, include_geojson=False)
    if not trail:
        raise HTTPException(status_code=404, detail="Trail not found")
    src_path = Path(trail["file_path"])
    if not src_path.exists():
        raise HTTPException(
            status_code=404,
            detail=(f"Send failed for “{trail['name']}” "
                    f"(source: {trail.get('source') or 'unknown'}): "
                    f"GPX file missing on disk ({src_path.name})"))

    target_dir, devices_snapshot = _resolve_device_target(req.target_dir or "")
    from app.share import sanitize_share_filename

    send_name = (sanitize_share_filename(f"{trail['name']}.gpx")
                 if req.include_turn_cues else src_path.name)
    capacity = _check_course_capacity(
        target_dir, devices_snapshot, [send_name], req.confirm_over_limit)
    raw_src = src_path.read_bytes()
    data, cues, note = _course_payload(
        raw_src, trail["name"], req.include_turn_cues)
    try:
        if req.include_turn_cues and not note:
            dest = _send_course_bytes(data, trail["name"], target_dir,
                                      devices_snapshot)
        else:
            from app.trips import flatten_gpx_for_external_export

            flat_src = flatten_gpx_for_external_export(raw_src)
            if flat_src != raw_src:
                dest = _send_course_bytes(flat_src, trail["name"], target_dir,
                                          devices_snapshot)
            else:
                dest = copy_gpx_to_device(src_path, target_dir,
                                          devices=devices_snapshot)
    except PermissionError as exc:
        raise HTTPException(
            status_code=403,
            detail=(f"Send failed for “{trail['name']}” "
                    f"(source: {trail.get('source') or 'unknown'}): {exc}"))
    except Exception as exc:
        raise HTTPException(
            status_code=500,
            detail=(f"Send failed for “{trail['name']}” "
                    f"(source: {trail.get('source') or 'unknown'}): "
                    f"failed to copy GPX to device: {exc}"))

    return {"status": "sent", "destination": str(dest), "filename": dest.name,
            "turn_cues": len(cues), "note": note, "capacity": capacity}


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
    for index, it in enumerate(req.items):
        if index:
            from app.strava import _STRAVA_PACE_S, _STRAVA_SLEEP

            await _STRAVA_SLEEP(_STRAVA_PACE_S)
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


class StravaSendGarminRequest(BaseModel):
    kind: str
    strava_id: str
    name: str
    target_dir: str | None = None
    include_turn_cues: bool = True
    date_prefix: bool = False
    confirm_over_limit: bool = False


@app.post("/api/strava/send-to-garmin")
async def api_strava_send_to_garmin(req: StravaSendGarminRequest) -> dict[str, Any]:
    """One-click Strava starred segment/route -> Garmin course.

    Downloads the geometry, rebuilds turn cues, and copies straight
    to the device. No library import is required (disclosed in the
    response); importing first remains available for dedup/records.
    """
    from datetime import date as _date

    from app.strava import download_strava_item_gpx

    settings = load_settings()
    try:
        gpx_bytes, _fname = await download_strava_item_gpx(
            req.kind, req.strava_id, req.name, settings)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=502, detail=f"Strava download failed: {exc}")

    course_name = req.name.strip() or "Strava Course"
    if req.date_prefix and not course_name[:10].replace("-", "").isdigit():
        course_name = f"{_date.today().isoformat()} {course_name}"
    data, cues, note = _course_payload(gpx_bytes, course_name,
                                       req.include_turn_cues)
    target_dir, devices_snapshot = _resolve_device_target(req.target_dir or "")
    from app.share import sanitize_share_filename

    capacity = _check_course_capacity(
        target_dir, devices_snapshot,
        [sanitize_share_filename(f"{course_name}.gpx")],
        req.confirm_over_limit)
    try:
        dest = _send_course_bytes(data, course_name, target_dir,
                                  devices_snapshot)
    except PermissionError as exc:
        raise HTTPException(status_code=403, detail=str(exc))
    except Exception as exc:
        raise HTTPException(status_code=500, detail=f"Failed to copy course to device: {exc}")
    return {
        "status": "sent",
        "destination": str(dest),
        "filename": dest.name,
        "course_name": course_name,
        "turn_cues": len(cues),
        "cues": [{"kind": c["kind"], "distance_m": c["distance_m"]}
                 for c in cues],
        "imported_to_library": False,
        "note": note,
        "capacity": capacity,
    }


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
    from urllib.parse import urlparse
    from app.sources.base import USER_AGENT

    raw_url = req.url.strip()
    try:
        await validate_public_url(raw_url)
    except UnsafeUrlError as exc:
        raise HTTPException(status_code=400, detail=str(exc))

    settings = load_settings()
    parsed_url = urlparse(raw_url)
    host_l = (parsed_url.hostname or "").lower()

    # Handle RideWithGPS route URLs directly via our adapter
    rw_match = (
        re.match(r"^/routes/(\d+)(?:/|$)", parsed_url.path or "")
        if host_l in ("ridewithgps.com", "www.ridewithgps.com")
        else None
    )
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
    ct_match = (
        re.match(r"^/m/([A-Za-z0-9]+)(?:/|$)", parsed_url.path or "")
        if host_l in ("caltopo.com", "www.caltopo.com")
        else None
    )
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
    include_unnamed: bool = Query(default=False),
) -> dict[str, Any]:
    from app.explore import plan_explore_tiles

    return plan_explore_tiles(
        south, north, west, east, refresh=refresh, include_unnamed=include_unnamed
    )


@app.get("/api/explore/bbox")
async def api_explore_bbox(
    south: float = Query(...),
    north: float = Query(...),
    west: float = Query(...),
    east: float = Query(...),
    refresh: bool = Query(default=False),
    tile_key: str | None = Query(default=None),
    zoom: float | None = Query(default=None),
    include_unnamed: bool = Query(default=False),
) -> dict[str, Any]:
    from app.explore import explore_bbox

    try:
        return await explore_bbox(
            south,
            north,
            west,
            east,
            refresh=refresh,
            tile_key=tile_key,
            zoom=zoom,
            include_unnamed=include_unnamed,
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
    include_unnamed: bool = Query(default=False),
):
    from fastapi.responses import StreamingResponse
    from app.explore import stream_explore_bbox

    async def _ndjson_gen():
        try:
            async for evt in stream_explore_bbox(
                south,
                north,
                west,
                east,
                refresh=refresh,
                tile_key=tile_key,
                zoom=zoom,
                include_unnamed=include_unnamed,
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
    include_unnamed: bool = Query(default=False),
) -> Response:
    """Cached discovered + library bundle, decimated by zoom.

    Split from /api/explore/plan (tiles only) so scanning starts without
    waiting for geometry; repeat pans hit the fingerprint response cache.
    Aborted pans (client disconnected) skip the build entirely instead
    of stacking zombie work on the worker pool.
    """
    from app.explore import get_cached_explore_bbox_bytes

    if await request.is_disconnected():
        raise HTTPException(status_code=499, detail="Client disconnected")
    loop = asyncio.get_running_loop()
    # Pre-serialized bytes: repeat pans never re-dump multi-MB JSON on
    # the event loop (see explore.get_cached_explore_bbox_bytes).
    body = await loop.run_in_executor(
        get_worker_pool(), get_cached_explore_bbox_bytes,
        south, north, west, east, zoom, include_unnamed,
    )
    return Response(content=body, media_type="application/json")


@app.get("/api/explore/unnamed-hit")
def api_explore_unnamed_hit(
    lat: float = Query(...),
    lon: float = Query(...),
    radius_m: float = Query(default=85.0, ge=10.0, le=300.0),
) -> dict[str, Any]:
    """Check whether (lat, lon) is on/near an excluded cached unnamed OSM trail."""
    from app.database import find_nearby_unnamed_in_bbox

    return {"hit": find_nearby_unnamed_in_bbox(lat, lon, radius_m=radius_m)}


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
def api_clear_cached_trails() -> dict[str, Any]:
    """Clear cached Explore trails only; cached map tiles are untouched.

    Tiles have their own distinct clear: DELETE /api/tiles/cache.
    """
    from app.database import clear_discovered_cache
    from app.http_client import _OSM_BBOX_CACHE

    removed = clear_discovered_cache()
    _OSM_BBOX_CACHE.clear()
    return {"cleared": removed}


@app.get("/api/tiles/stats")
def api_tile_cache_stats() -> dict[str, Any]:
    settings = load_settings()
    return {**tile_cache.stats(), "enabled": settings.tile_cache_enabled,
            "cap_mb": settings.tile_cache_max_mb,
            "sources": sorted(TILE_SOURCES)}


@app.delete("/api/tiles/cache")
def api_clear_tile_cache() -> dict[str, Any]:
    """Clear cached map tiles only; cached Explore trails are untouched."""
    tiles = tile_cache.clear()
    return {"tiles_cleared": tiles["tiles"], "tile_bytes_cleared": tiles["bytes"]}


@app.get("/api/tiles/{source}/{z}/{x}/{y}.png")
async def api_tile(source: str, z: int, x: int, y: int, request: Request) -> Response:
    """Passive tile proxy/cache for permitted sources only.

    Esri satellite and RainViewer radar are not in TILE_SOURCES and are
    never proxied or stored; the frontend loads them directly.
    """
    src = TILE_SOURCES.get(source)
    if src is None or not validate_tile_coords(src, z, x, y):
        raise HTTPException(status_code=400, detail="Unknown tile source or coordinates")
    tc_enabled, tc_max_mb = _get_tile_cache_settings()
    status, body, ctype, state, max_age, etag = await tile_cache.get_tile(
        source, z, x, y,
        enabled=tc_enabled,
        cap_bytes=tc_max_mb * 1024 * 1024,
    )
    if status != 200:
        raise HTTPException(status_code=status, detail="Tile unavailable")
    # Browser max-age mirrors the server entry's remaining TTL (source
    # TTLs 7-90 days, not a flat day); ETag lets the eventual
    # revalidation answer 304 with no body.
    headers = {
        "Cache-Control": f"private, max-age={max_age}",
        "X-FindTrails-Tile-Cache": state,
    }
    if etag:
        headers["ETag"] = etag
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers=headers)
    return Response(content=body, media_type=ctype, headers=headers)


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
        if not prof.get("has_elevation"):
            # Partial elevation (some gain, too few points for a
            # profile) also gets the DEM/API enrichment pass.
            enriched, did = enrich_gpx_elevation(gpx_data)
            if did:
                gpx_data = enriched
                parsed = parse_gpx_bytes(
                    gpx_data, fallback_name=fname, override_name=name)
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
    # Watcher status rides along (cheap in-memory read) so the queue
    # poll doesn't also fetch the full settings payload every 2.5 s.
    return {**download_manager.get_status(),
            "watcher": downloads_watcher.get_status()}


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
    from app.config import settings_load_warning

    return {
        "settings": public_settings(load_settings()),
        "settings_warning": settings_load_warning(),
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
    _set_tile_cache_settings(saved.tile_cache_enabled, saved.tile_cache_max_mb)
    downloads_watcher.sync_with_settings(saved)
    return {
        "settings": public_settings(saved),
        "watcher": downloads_watcher.get_status(),
    }


UI_STATE_FILE = DATA_DIR / "ui_state.json"
_UI_STATE_LOCK = threading.Lock()
_GEOCODE_CACHE: BoundedTTLCache = BoundedTTLCache(maxsize=256, ttl_seconds=None)


def _parse_direct_coordinates(raw: str) -> tuple[float, float] | None:
    """Parse pasted coordinates in Decimal Degrees, DM, or DMS formats.

    Examples:
      33.5142, -112.0123
      33.5142 -112.0123
      33.5142° N, 112.0123° W
      N33.5142 W112.0123
      33°30'51.1"N 112°00'44.3"W
      33° 30.85' N, 112° 00.74' W
    """
    import re

    s = str(raw or "").strip()
    if not s or len(s) > 120:
        return None
    # Strip optional "lat:" / "lon:" / "lng:" labels and outer parentheses
    cleaned = re.sub(r"\b(?:lat(?:itude)?|lon(?:gitude)?|lng)\s*[:=]\s*", "", s, flags=re.IGNORECASE)
    cleaned = re.sub(r"\s+", " ", cleaned.strip().strip("()[]"))

    # 1. DMS: 33°30'51.1"N 112°00'44.3"W (or spaces instead of symbols)
    dms_re = re.compile(
        r"""^ ?([NS])? ?([+-]?\d{1,2}) ?[°d: ] ?(\d{1,2}) ?['m′: ] ?(\d{1,2}(?:\.\d+)?) ?(?:["s″])? ?([NS])?"""
        r"""(?: ?[,;/] ?| )"""
        r"""([EW])? ?([+-]?\d{1,3}) ?[°d: ] ?(\d{1,2}) ?['m′: ] ?(\d{1,2}(?:\.\d+)?) ?(?:["s″])? ?([EW])? ?$""",
        re.IGNORECASE,
    )
    m = dms_re.match(cleaned)
    if m:
        ns1, d1, m1, s1, ns2, ew1, d2, m2, s2, ew2 = m.groups()
        d1f, m1f, s1f = float(d1), float(m1), float(s1)
        d2f, m2f, s2f = float(d2), float(m2), float(s2)
        if m1f >= 60 or s1f >= 60 or m2f >= 60 or s2f >= 60:
            return None
        lat = abs(d1f) + m1f / 60.0 + s1f / 3600.0
        lon = abs(d2f) + m2f / 60.0 + s2f / 3600.0
        ns = (ns1 or ns2 or "").upper()
        ew = (ew1 or ew2 or "").upper()
        if ns == "S" or d1.startswith("-"):
            lat = -lat
        if ew == "W" or d2.startswith("-"):
            lon = -lon
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)
        return None

    # 2. Degrees + decimal minutes (DM): 33° 30.85' N, 112° 00.74' W
    dm_re = re.compile(
        r"""^ ?([NS])? ?([+-]?\d{1,2}) ?[°d] ?(\d{1,2}(?:\.\d+)?) ?['m′]? ?([NS])?"""
        r"""(?: ?[,;/] ?| )"""
        r"""([EW])? ?([+-]?\d{1,3}) ?[°d] ?(\d{1,2}(?:\.\d+)?) ?['m′]? ?([EW])? ?$""",
        re.IGNORECASE,
    )
    m = dm_re.match(cleaned)
    if m:
        ns1, d1, m1, ns2, ew1, d2, m2, ew2 = m.groups()
        d1f, m1f = float(d1), float(m1)
        d2f, m2f = float(d2), float(m2)
        if m1f >= 60 or m2f >= 60:
            return None
        lat = abs(d1f) + m1f / 60.0
        lon = abs(d2f) + m2f / 60.0
        ns = (ns1 or ns2 or "").upper()
        ew = (ew1 or ew2 or "").upper()
        if ns == "S" or d1.startswith("-"):
            lat = -lat
        if ew == "W" or d2.startswith("-"):
            lon = -lon
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)
        return None

    # 3. Decimal degrees: 33.5142, -112.0123 | 33.5142 -112.0123 | 33.5142°N 112.0123°W
    dd_re = re.compile(
        r"""^ ?([NS])? ?([+-]?\d{1,2}(?:\.\d+)?) ?°? ?([NS])?"""
        r"""(?: ?[,;/] ?| )"""
        r"""([EW])? ?([+-]?\d{1,3}(?:\.\d+)?) ?°? ?([EW])? ?$""",
        re.IGNORECASE,
    )
    m = dd_re.match(cleaned)
    if m:
        ns1, v1, ns2, ew1, v2, ew2 = m.groups()
        # Require at least one decimal point or cardinal direction so bare integers like "10 20" aren't treated as coords
        if "." not in v1 and "." not in v2 and not (ns1 or ns2 or ew1 or ew2):
            return None
        lat = float(v1)
        lon = float(v2)
        ns = (ns1 or ns2 or "").upper()
        ew = (ew1 or ew2 or "").upper()
        if ns == "S":
            lat = -abs(lat)
        elif ns == "N":
            lat = abs(lat)
        if ew == "W":
            lon = -abs(lon)
        elif ew == "E":
            lon = abs(lon)
        if -90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0:
            return round(lat, 6), round(lon, 6)
    return None


@app.get("/api/geocode")
async def api_geocode(q: str = Query(..., min_length=2, max_length=120)) -> dict[str, Any]:
    import time
    from app.geocoder import reverse_geocode_offline
    from app.http_client import get_async_client

    direct_coords = _parse_direct_coordinates(q)
    if direct_coords is not None:
        lat, lon = direct_coords
        country, state = reverse_geocode_offline(lat, lon)
        loc_parts = [p for p in (state, country) if p and p.lower() != "unknown"]
        loc_str = ", ".join(loc_parts)
        coord_label = f"{lat:.5f}, {lon:.5f}"
        pad_lat = 0.006
        pad_lon = 0.008
        return {
            "query": q,
            "results": [
                {
                    "name": coord_label,
                    "display_name": f"{coord_label} • {loc_str}" if loc_str else coord_label,
                    "type": "coordinates",
                    "is_coordinates": True,
                    "lat": round(lat, 6),
                    "lon": round(lon, 6),
                    "bbox": [
                        round(lon - pad_lon, 6),
                        round(lat - pad_lat, 6),
                        round(lon + pad_lon, 6),
                        round(lat + pad_lat, 6),
                    ],
                }
            ],
        }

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


class PinCreateRequest(BaseModel):
    name: str = Field(..., min_length=1, max_length=140)
    lat: float = Field(..., ge=-90.0, le=90.0)
    lon: float = Field(..., ge=-180.0, le=180.0)
    notes: str = Field(default="", max_length=2000)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str) -> str:
        s = str(v or "").strip()
        if not s:
            raise ValueError("Pin name is required.")
        return s


class PinUpdateRequest(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=140)
    lat: float | None = Field(default=None, ge=-90.0, le=90.0)
    lon: float | None = Field(default=None, ge=-180.0, le=180.0)
    notes: str | None = Field(default=None, max_length=2000)

    @field_validator("name")
    @classmethod
    def _strip_name(cls, v: str | None) -> str | None:
        if v is None:
            return None
        s = str(v).strip()
        if not s:
            raise ValueError("Pin name cannot be blank.")
        return s


def _build_pin_gpx_bytes(name: str, lat: float, lon: float, notes: str = "") -> bytes:
    import gpxpy.gpx

    gpx = gpxpy.gpx.GPX()
    gpx.creator = "FindTrails"
    gpx.name = name
    gpx.waypoints.append(
        gpxpy.gpx.GPXWaypoint(
            latitude=round(float(lat), 6),
            longitude=round(float(lon), 6),
            name=name,
            symbol="Pin, Red",
            description=(notes or "").strip() or None,
        )
    )
    return gpx.to_xml().encode("utf-8")


@app.post("/api/pins")
def api_create_pin(req: PinCreateRequest) -> dict[str, Any]:
    from app.geocoder import reverse_geocode_offline, sanitize_fs_name

    lat = round(float(req.lat), 6)
    lon = round(float(req.lon), 6)
    name = req.name.strip()
    notes = (req.notes or "").strip()
    country, state = reverse_geocode_offline(lat, lon)

    gpx_bytes = _build_pin_gpx_bytes(name, lat, lon, notes)
    sha = hashlib.sha256(gpx_bytes).hexdigest()
    # Ensure uniqueness even if user drops a second pin with identical coords/name
    import time as _time
    unique_sha = hashlib.sha256(f"pin:{sha}:{_time.time_ns()}".encode()).hexdigest()

    settings = load_settings()
    pins_dir = Path(settings.trails_dir).expanduser().resolve() / "Pins"
    pins_dir.mkdir(parents=True, exist_ok=True)
    safe = sanitize_fs_name(name) or "pin"
    fname = f"{safe}_{unique_sha[:8]}.gpx"
    fpath = pins_dir / fname
    fpath.write_bytes(gpx_bytes)

    geojson_str = json.dumps({"type": "Point", "coordinates": [lon, lat]})
    record = {
        "name": name,
        "filename": fname,
        "file_path": str(fpath),
        "country": country,
        "state": state,
        "source": "pin",
        "source_id": f"pin:{unique_sha[:16]}",
        "source_url": None,
        "sha256": unique_sha,
        "distance_km": 0.0,
        "elevation_gain_m": 0.0,
        "elevation_loss_m": 0.0,
        "route_type": "Pin",
        "difficulty": "",
        "activities": [],
        "gpx_date": "",
        "notes": notes,
        "min_lat": lat,
        "max_lat": lat,
        "min_lon": lon,
        "max_lon": lon,
        "center_lat": lat,
        "center_lon": lon,
        "start_lat": lat,
        "start_lon": lon,
        "end_lat": lat,
        "end_lon": lon,
        "point_count": 1,
        "is_custom": True,
        "geojson": geojson_str,
    }
    saved = insert_trail(record)
    _GEOJSON_RESPONSE_CACHE.clear()
    return {"pin": saved}


@app.patch("/api/pins/{pin_id}")
def api_update_pin(pin_id: int, req: PinUpdateRequest) -> dict[str, Any]:
    from app.geocoder import reverse_geocode_offline

    existing = get_trail_by_id(pin_id, include_geojson=False)
    if not existing or str(existing.get("source") or "").lower() != "pin":
        raise HTTPException(status_code=404, detail="Pin not found")

    new_name = req.name.strip() if req.name is not None else str(existing["name"])
    new_notes = req.notes.strip() if req.notes is not None else str(existing.get("notes") or "")
    old_lat = float(existing["center_lat"])
    old_lon = float(existing["center_lon"])
    new_lat = round(float(req.lat), 6) if req.lat is not None else old_lat
    new_lon = round(float(req.lon), 6) if req.lon is not None else old_lon
    moved = abs(new_lat - old_lat) > 1e-6 or abs(new_lon - old_lon) > 1e-6

    country, state = (
        reverse_geocode_offline(new_lat, new_lon)
        if moved
        else (str(existing.get("country") or "Unknown"), str(existing.get("state") or "Unknown"))
    )

    gpx_bytes = _build_pin_gpx_bytes(new_name, new_lat, new_lon, new_notes)
    import time as _time
    unique_sha = hashlib.sha256(f"pin:{pin_id}:{hashlib.sha256(gpx_bytes).hexdigest()}:{_time.time_ns()}".encode()).hexdigest()
    fp = existing.get("file_path")
    if fp:
        try:
            Path(fp).parent.mkdir(parents=True, exist_ok=True)
            Path(fp).write_bytes(gpx_bytes)
        except OSError:
            pass

    geojson_str = json.dumps({"type": "Point", "coordinates": [new_lon, new_lat]})
    updated = update_pin_trail(
        pin_id,
        name=new_name,
        notes=new_notes,
        lat=new_lat,
        lon=new_lon,
        country=country,
        state=state,
        sha256=unique_sha,
        geojson=geojson_str,
        invalidate_adjacent_connectors=moved,
    )
    if not updated:
        raise HTTPException(status_code=404, detail="Pin not found")
    _GEOJSON_RESPONSE_CACHE.clear()
    return {"pin": updated, "moved": moved}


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
    import tempfile

    try:
        raw = await request.body()
        if len(raw) > 5 * 1024 * 1024:
            raise HTTPException(status_code=413, detail="UI state payload too large")
        data = json.loads(raw.decode("utf-8")) if raw else {}
        if not isinstance(data, dict):
            raise HTTPException(status_code=400, detail="Expected JSON object")
        payload = json.dumps(data, separators=(",", ":")).encode("utf-8")
        with _UI_STATE_LOCK:
            DATA_DIR.mkdir(parents=True, exist_ok=True)
            fd, tmp_name = tempfile.mkstemp(dir=str(DATA_DIR), prefix="ui_state.", suffix=".tmp")
            try:
                with os.fdopen(fd, "wb") as fh:
                    fh.write(payload)
                os.replace(tmp_name, UI_STATE_FILE)
            except BaseException:
                try:
                    os.unlink(tmp_name)
                except OSError:
                    pass
                raise
            # Also write a pretty-printed snapshot of the active Planner view for easy inspection
            planner_snap = data.get("planner")
            if isinstance(planner_snap, dict) and planner_snap.get("tripId") is not None:
                planner_file = DATA_DIR / "planner_last_view.json"
                p_payload = json.dumps(planner_snap, indent=2).encode("utf-8")
                pfd, ptmp = tempfile.mkstemp(dir=str(DATA_DIR), prefix="planner_last.", suffix=".tmp")
                try:
                    with os.fdopen(pfd, "wb") as pfh:
                        pfh.write(p_payload)
                    os.replace(ptmp, planner_file)
                except BaseException:
                    try:
                        os.unlink(ptmp)
                    except OSError:
                        pass
                    raise
        return {"ok": True}
    except HTTPException:
        raise
    except Exception as exc:
        raise HTTPException(status_code=400, detail=f"Invalid UI state: {exc}")


# ---------------------------------------------------------------- my trips
# Ordered collections of My Trails library trails (app/trips.py).
# Auth middleware covers every /api/* route.

class TripRequest(BaseModel):
    name: str | None = None
    start_date: str | None = None
    end_date: str | None = None
    notes: str | None = None
    archived: bool | None = None
    area_bbox: dict[str, float] | None = None
    area_label: str | None = None
    connector_rules: dict[str, Any] | None = None


class TripTrailsRequest(BaseModel):
    trail_ids: list[int] = Field(..., min_length=1, max_length=500)


class TripAreaTrailsRequest(BaseModel):
    trail_ids: list[int] = Field(default_factory=list, max_length=500)
    cache_keys: list[str] = Field(default_factory=list, max_length=500)


class TripAreaScanRequest(BaseModel):
    area_bbox: dict[str, Any] | None = None
    refresh: bool = False
    include_unnamed: bool = False


class TripTrailUpdateRequest(BaseModel):
    day_date: str | None = None
    day_label: str | None = None
    note: str | None = None
    reversed: bool | None = None
    trim_start_idx: int | None = None
    trim_end_idx: int | None = None
    reset_trim: bool | None = None


class TripTrailReplaceRequest(BaseModel):
    new_trail_id: int
    reversed: bool = False
    trim_start_idx: int | None = None
    trim_end_idx: int | None = None


class TripReversalsApplyRequest(BaseModel):
    reversals: dict[int, bool] = Field(default_factory=dict)


class TripConnectorGenerateRequest(BaseModel):
    rules: dict[str, Any] | None = None


class TripConnectorPromoteRequest(BaseModel):
    new_name: str = ""


class TripConnectorSelectRequest(BaseModel):
    profile: str = Field(max_length=32)


class TripConnectorSwapTrailRequest(BaseModel):
    trail_index: int | None = None
    name: str = ""
    trail_id: int | None = None
    cache_key: str = ""


class TripSaveCombinedRequest(BaseModel):
    new_name: str | None = Field(default=None, max_length=160)
    mode: str = Field(default="update", pattern="^(update|as_new)$")


class TripExportRequest(BaseModel):
    date_prefix: bool = True


class TripSendRequest(BaseModel):
    target_dir: str | None = None
    date_prefix: bool = True
    include_turn_cues: bool = True
    confirm_over_limit: bool = False


def _trip_or_404(trip_id: int, include_geojson: bool = False) -> dict[str, Any]:
    from app.trips import get_trip

    trip = get_trip(trip_id, include_geojson=include_geojson)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return trip


def _format_trip_response(trip: dict[str, Any]) -> dict[str, Any]:
    """Strip internal file paths while keeping full trail and connector geometry so
    winding switchbacks and cut/connector alignments never collapse into straight lines."""
    for member in trip.get("trails") or []:
        member.pop("file_path", None)
    return trip


@app.get("/api/trips")
def api_list_trips(include_archived: bool = Query(default=False)) -> dict[str, Any]:
    from app.share_link import list_active_links
    from app.trips import list_trips

    active_by_trip: dict[str, dict[str, Any]] = {}
    for link in list_active_links("trip:"):
        subj = str(link.get("subject") or "")
        parts = subj.split(":")
        if len(parts) >= 2 and parts[1].isdigit():
            tid = parts[1]
            prev = active_by_trip.get(tid)
            if prev is None or (link.get("expires_at") or 0) > (prev.get("expires_at") or 0):
                active_by_trip[tid] = link
    return {
        "trips": list_trips(include_archived=include_archived),
        "active_share_links": active_by_trip,
    }


@app.get("/api/trips/memberships")
def api_trip_memberships() -> dict[str, Any]:
    from app.trips import list_trips, trip_memberships

    # Slim Route Builder plan summaries so My Trails "Built Routes" can
    # list every plan, including ones not yet saved as a combined GPX
    # (source=planned_trip) -- otherwise Built Routes can read (0)
    # while Route Builder shows the plan.
    trips = [
        {
            "id": t["id"],
            "name": t["name"],
            "trail_count": t.get("trail_count") or 0,
            "combined_distance_km": t.get("combined_distance_km"),
            "combined_elevation_gain_m": t.get("combined_elevation_gain_m"),
            "total_distance_km": t.get("total_distance_km"),
            "total_elevation_gain_m": t.get("total_elevation_gain_m"),
            "updated_at": t.get("updated_at"),
            "created_at": t.get("created_at"),
        }
        for t in list_trips(include_archived=False)
    ]
    return {"memberships": trip_memberships(), "trips": trips}


@app.post("/api/trips")
def api_create_trip(req: TripRequest) -> dict[str, Any]:
    from app.trips import create_trip

    try:
        trip = create_trip(
            req.name,
            req.start_date,
            req.end_date,
            req.notes,
            area_bbox=req.area_bbox,
            area_label=req.area_label or "",
            connector_rules=req.connector_rules,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"trip": _format_trip_response(trip)}


@app.get("/api/trips/{trip_id}")
def api_get_trip(trip_id: int) -> dict[str, Any]:
    trip = _trip_or_404(trip_id, include_geojson=True)
    return {"trip": _format_trip_response(trip)}


@app.patch("/api/trips/{trip_id}")
def api_update_trip(trip_id: int, req: TripRequest) -> dict[str, Any]:
    from app.trips import update_trip

    try:
        trip = update_trip(trip_id, req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": trip}


@app.delete("/api/trips/{trip_id}")
def api_delete_trip(trip_id: int) -> dict[str, Any]:
    from app.trips import delete_trip

    if not delete_trip(trip_id):
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"ok": True}


@app.post("/api/trips/{trip_id}/duplicate")
def api_duplicate_trip(trip_id: int) -> dict[str, Any]:
    from app.trips import duplicate_trip

    trip = duplicate_trip(trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": trip}


@app.post("/api/trips/{trip_id}/trails")
def api_add_trip_trails(trip_id: int, req: TripTrailsRequest) -> dict[str, Any]:
    from app.trips import add_trails_to_trip

    try:
        trip = add_trails_to_trip(trip_id, req.trail_ids)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": trip}


@app.delete("/api/trips/{trip_id}/trails/{trail_id}")
def api_remove_trip_trail(trip_id: int, trail_id: int) -> dict[str, Any]:
    from app.trips import remove_trail_from_trip

    _trip_or_404(trip_id)
    if not remove_trail_from_trip(trip_id, trail_id):
        raise HTTPException(status_code=404, detail="Trail is not in this trip")
    return {"trip": _trip_or_404(trip_id)}


@app.patch("/api/trips/{trip_id}/trails/{trail_id}")
def api_update_trip_trail(
    trip_id: int, trail_id: int, req: TripTrailUpdateRequest
) -> dict[str, Any]:
    from app.trips import update_trip_trail

    try:
        trip = update_trip_trail(trip_id, trail_id, req.model_dump(exclude_unset=True))
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trail is not in this trip")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/trails/{trail_id}/replace")
def api_replace_trip_trail(
    trip_id: int, trail_id: int, req: TripTrailReplaceRequest
) -> dict[str, Any]:
    from app.trips import replace_trip_trail

    try:
        trip = replace_trip_trail(
            trip_id,
            trail_id,
            req.new_trail_id,
            reversed_flag=req.reversed,
            trim_start_idx=req.trim_start_idx,
            trim_end_idx=req.trim_end_idx,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trail is not in this trip")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/reorder")
def api_reorder_trip_trails(trip_id: int, req: TripTrailsRequest) -> dict[str, Any]:
    from app.trips import reorder_trip_trails

    trip = reorder_trip_trails(trip_id, req.trail_ids)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.get("/api/trips/{trip_id}/area-candidates")
def api_trip_area_candidates(
    trip_id: int, include_unnamed: bool = Query(default=False)
) -> dict[str, Any]:
    from app.trips import get_trip_area_candidates

    data = get_trip_area_candidates(trip_id, include_unnamed=include_unnamed)
    if data is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    return data


@app.post("/api/trips/{trip_id}/area-candidates/scan")
async def api_scan_trip_area_candidates(
    trip_id: int, req: TripAreaScanRequest
) -> dict[str, Any]:
    from app.trips import scan_trip_area_candidates

    try:
        data = await scan_trip_area_candidates(
            trip_id,
            area_bbox=req.area_bbox,
            refresh=req.refresh,
            include_unnamed=req.include_unnamed,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if data is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    return data


@app.post("/api/trips/{trip_id}/area-trails")
async def api_add_trip_area_trails(
    trip_id: int, req: TripAreaTrailsRequest
) -> dict[str, Any]:
    from app.trips import add_area_candidates_to_trip

    if not req.trail_ids and not req.cache_keys:
        raise HTTPException(status_code=400, detail="Select at least one area trail to add")
    try:
        trip = await add_area_candidates_to_trip(
            trip_id, trail_ids=req.trail_ids, cache_keys=req.cache_keys
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.get("/api/trips/{trip_id}/trails/{trail_id}/geometry")
def api_get_trip_member_geometry(trip_id: int, trail_id: int) -> dict[str, Any]:
    from app.trips import get_trip_member_full_geometry

    _trip_or_404(trip_id)
    geom = get_trip_member_full_geometry(trip_id, trail_id)
    if not geom:
        raise HTTPException(status_code=404, detail="Trail is not in this trip")
    return geom


@app.post("/api/trips/{trip_id}/connectors/preview-reversals")
def api_preview_trip_reversals(
    trip_id: int, leg_index: int | None = None
) -> dict[str, Any]:
    from app.trips import preview_trip_reversals

    proposals = preview_trip_reversals(trip_id, leg_index=leg_index)
    if proposals is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"proposals": proposals}


@app.post("/api/trips/{trip_id}/connectors/apply-reversals")
def api_apply_trip_reversals(
    trip_id: int, req: TripReversalsApplyRequest
) -> dict[str, Any]:
    from app.trips import apply_trip_reversals

    trip = apply_trip_reversals(trip_id, req.reversals)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/connectors/corridors")
def api_preview_trip_corridors(
    trip_id: int,
    req: TripConnectorGenerateRequest,
    include_return: bool = Query(default=False),
) -> dict[str, Any]:
    from app.trips import preview_trip_corridors

    corridors = preview_trip_corridors(
        trip_id, rules_override=req.rules, include_return=include_return
    )
    if corridors is None:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"corridors": corridors}


@app.post("/api/trips/{trip_id}/connectors/leg/{leg_index}/generate")
async def api_generate_trip_connector_leg(
    trip_id: int, leg_index: int, req: TripConnectorGenerateRequest
) -> dict[str, Any]:
    from app.trips import generate_trip_connector_leg

    try:
        trip = await generate_trip_connector_leg(
            trip_id, leg_index, rules_override=req.rules
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip), "leg_index": leg_index}


@app.post("/api/trips/{trip_id}/connectors/generate")
async def api_generate_trip_connectors(
    trip_id: int, req: TripConnectorGenerateRequest
) -> dict[str, Any]:
    from app.trips import generate_trip_connectors

    try:
        trip = await generate_trip_connectors(trip_id, rules_override=req.rules)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/connectors/{leg_index}/select")
def api_select_trip_connector_variant(
    trip_id: int, leg_index: int, req: TripConnectorSelectRequest
) -> dict[str, Any]:
    from app.trips import select_connector_variant

    try:
        trip = select_connector_variant(trip_id, leg_index, req.profile)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/connectors/{leg_index}/swap-trail")
async def api_swap_trip_connector_trail(
    trip_id: int, leg_index: int, req: TripConnectorSwapTrailRequest
) -> dict[str, Any]:
    from app.trips import swap_connector_trail

    try:
        result = await swap_connector_trail(
            trip_id,
            leg_index,
            trail_index=req.trail_index,
            name=req.name,
            trail_id=req.trail_id,
            cache_key=req.cache_key,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not result:
        raise HTTPException(status_code=404, detail="Trip not found")
    result["trip"] = _format_trip_response(result["trip"])
    return result


@app.delete("/api/trips/{trip_id}/connectors")
def api_clear_trip_connectors(trip_id: int) -> dict[str, Any]:
    from app.trips import clear_trip_connectors

    trip = clear_trip_connectors(trip_id)
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.delete("/api/trips/{trip_id}/connectors/{leg_index}")
def api_delete_trip_connector(trip_id: int, leg_index: int) -> dict[str, Any]:
    from app.trips import delete_trip_connector

    try:
        trip = delete_trip_connector(trip_id, leg_index)
    except ValueError as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/connectors/{leg_index}/reverse")
def api_reverse_trip_connector(trip_id: int, leg_index: int) -> dict[str, Any]:
    from app.trips import reverse_trip_connector

    try:
        trip = reverse_trip_connector(trip_id, leg_index)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not trip:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(trip)}


@app.post("/api/trips/{trip_id}/connectors/{leg_index}/promote")
def api_promote_trip_connector(
    trip_id: int, leg_index: int, req: TripConnectorPromoteRequest | None = None
) -> dict[str, Any]:
    from app.trips import promote_trip_connector_to_trail

    try:
        res = promote_trip_connector_to_trail(
            trip_id, leg_index, new_name=(req.new_name if req else "")
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    if not res:
        raise HTTPException(status_code=404, detail="Trip not found")
    return {"trip": _format_trip_response(res["trip"]), "trail": res["trail"]}


@app.post("/api/trips/{trip_id}/save-combined-gpx")
async def api_save_trip_combined_gpx(
    trip_id: int, req: TripSaveCombinedRequest
) -> dict[str, Any]:
    import asyncio
    from app.trips import save_trip_combined_gpx_to_library

    _trip_or_404(trip_id)
    loop = asyncio.get_running_loop()
    try:
        result = await loop.run_in_executor(
            get_worker_pool(),
            save_trip_combined_gpx_to_library,
            trip_id,
            req.new_name,
            req.mode,
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return result


def _trip_member_payload(
    trip: dict[str, Any], member: dict[str, Any], date_prefix: bool
) -> tuple[str, bytes] | None:
    """(filename, gpx bytes) for one trip member, date-prefixed on request.

    The library file is never touched: prefixing or loop-slicing/reversing
    operates only on the exported copy."""
    from app.trips import prefixed_course_name, render_member_export_bytes, safe_gpx_filename

    path = Path(member["file_path"])
    if not path.exists():
        return None
    raw_bytes = path.read_bytes()
    out_bytes = render_member_export_bytes(trip, member, raw_bytes, date_prefix)
    if not date_prefix:
        return path.name, out_bytes
    course_name = prefixed_course_name(trip, member)
    return safe_gpx_filename(course_name, path.stem), out_bytes


@app.get("/api/trips/{trip_id}/combined-gpx")
def api_download_trip_combined_gpx(trip_id: int) -> Response:
    from app.trips import build_trip_combined_gpx_bytes

    try:
        trip = _trip_or_404(trip_id)
        xml_bytes, clean_title, _meta = build_trip_combined_gpx_bytes(
            trip_id, plan_name=trip["name"], single_segment=True
        )
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    safe_name = f"{clean_title}.gpx"
    return Response(
        content=xml_bytes,
        media_type="application/gpx+xml",
        headers={"Content-Disposition": f'attachment; filename="{safe_name}"'},
    )


@app.post("/api/trips/{trip_id}/export-zip")
def api_export_trip_zip(trip_id: int, req: TripExportRequest) -> Response:
    import tempfile
    import zipfile

    from starlette.background import BackgroundTask

    trip = _trip_or_404(trip_id)
    if not trip["trails"]:
        raise HTTPException(status_code=400, detail="This trip has no trails yet")
    fd, tmp_name = tempfile.mkstemp(prefix="findtrails-trip-", suffix=".zip")
    os.close(fd)
    tmp_path = Path(tmp_name)
    used_names: set[str] = set()
    exported = 0
    try:
        with zipfile.ZipFile(
            tmp_path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=1
        ) as zf:
            for member in trip["trails"]:
                payload = _trip_member_payload(trip, member, req.date_prefix)
                if payload is None:
                    continue
                arc_name, data = payload
                stem, dot, ext = arc_name.rpartition(".")
                n = 2
                while arc_name.lower() in used_names:
                    arc_name = f"{stem} ({n}).{ext}" if dot else f"{arc_name} ({n})"
                    n += 1
                used_names.add(arc_name.lower())
                zf.writestr(arc_name, data)
                exported += 1
    except BaseException:
        tmp_path.unlink(missing_ok=True)
        raise
    if exported == 0:
        tmp_path.unlink(missing_ok=True)
        raise HTTPException(status_code=404, detail="No matching trail files found on disk")
    slug = "".join(
        c if c.isalnum() or c in " ._-()" else "_" for c in trip["name"]
    ).strip() or "trip"
    return FileResponse(
        path=str(tmp_path),
        media_type="application/zip",
        filename=f"{slug}.zip",
        headers={"X-FindTrails-Export-Count": str(exported)},
        background=BackgroundTask(tmp_path.unlink, missing_ok=True),
    )


@app.post("/api/trips/{trip_id}/send-to-usb")
def api_send_trip_to_usb(trip_id: int, req: TripSendRequest) -> dict[str, Any]:
    """Send every trip trail to the device in one operation.

    One detection snapshot for the whole trip; each trail is copied as
    its own course file (devices treat a course as one line), with the
    optional date prefix baked into the copy's internal name."""
    import tempfile

    trip = _trip_or_404(trip_id)
    if not trip["trails"]:
        raise HTTPException(status_code=400, detail="This trip has no trails yet")
    target_dir = (req.target_dir or "").strip()
    devices_snapshot = None
    if not target_dir:
        devices = detect_usb_gps_devices() or detect_usb_gps_devices(force_refresh=True)
        devices_snapshot = devices
        if not devices:
            raise HTTPException(
                status_code=404,
                detail="No Garmin USB drive detected. Plug in your watch or use Export.",
            )
        target_dir = devices[0]["target_dir"]

    # Names only (no file reads) for the capacity check.
    from app.trips import prefixed_course_name as _pcn
    from app.trips import safe_gpx_filename as _sgf

    _trip_names = [
        _sgf(_pcn(trip, _member), Path(_member["file_path"]).stem)
        if req.date_prefix else Path(_member["file_path"]).name
        for _member in trip["trails"]
    ]
    capacity = _check_course_capacity(
        target_dir, devices_snapshot, _trip_names, req.confirm_over_limit)
    sent: list[str] = []
    errors: list[dict[str, str]] = []
    used_names: set[str] = set()
    with tempfile.TemporaryDirectory(prefix="findtrails-trip-send-") as tmp:
        for member in trip["trails"]:
            payload = _trip_member_payload(trip, member, req.date_prefix)
            if payload is None:
                errors.append({"name": member["name"], "error": "GPX file missing on disk"})
                continue
            filename, data = payload
            if req.include_turn_cues:
                from app.trips import prefixed_course_name

                course_name = (
                    prefixed_course_name(trip, member)
                    if req.date_prefix else member["name"]
                )
                data, _cues, _note = _course_payload(data, course_name, True)
            stem, dot, ext = filename.rpartition(".")
            n = 2
            while filename.lower() in used_names:
                filename = f"{stem} ({n}).{ext}" if dot else f"{filename} ({n})"
                n += 1
            used_names.add(filename.lower())
            staged = Path(tmp) / filename
            staged.write_bytes(data)
            try:
                dest = copy_gpx_to_device(staged, target_dir, devices=devices_snapshot)
                sent.append(dest.name)
            except PermissionError as exc:
                raise HTTPException(status_code=403, detail=str(exc))
            except Exception as exc:
                errors.append({"name": member["name"], "error": str(exc)})
    return {"status": "sent", "sent": sent, "errors": errors, "capacity": capacity}


# ---------------------------------------------------------------- snapshots
# In-app snapshot gallery: images + JSON sidecars under data/snapshots/.
# Auth middleware covers every /api/* route; IDs are server UUIDs and
# client input never becomes a path (see app/snapshots.py).

@app.post("/api/snapshots")
async def api_save_snapshot(
    file: UploadFile = File(...),
    meta: str = Form("{}"),
    thumb: UploadFile | None = File(None),
) -> dict[str, Any]:
    try:
        raw_meta = json.loads(meta) if meta else {}
    except Exception:
        raise HTTPException(status_code=400, detail="Invalid snapshot metadata")
    image = await file.read(MAX_SNAPSHOT_BYTES + 1)
    # Optional client-generated 400px JPEG thumbnail for the gallery
    # grid. Read capped; save_snapshot ignores an invalid/oversize
    # thumb rather than failing the whole save.
    thumb_bytes = await thumb.read(MAX_THUMB_BYTES + 1) if thumb is not None else None
    try:
        record = await asyncio.to_thread(save_snapshot, image, raw_meta, thumb_bytes)
    except SnapshotError as exc:
        status = 413 if "too large" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc))
    return {"snapshot": record}


@app.get("/api/snapshots")
def api_list_snapshots(limit: int = Query(60, ge=1, le=200), offset: int = Query(0, ge=0)) -> dict[str, Any]:
    return list_snapshots(limit=limit, offset=offset)


@app.get("/api/snapshots/{snapshot_id}")
def api_get_snapshot(snapshot_id: str) -> dict[str, Any]:
    found = get_snapshot(snapshot_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return {"snapshot": found[0]}


# Snapshot IDs are server UUIDs and the bytes behind an ID never change
# (a backfilled thumb is a new file; the client versions the thumb URL
# by hasThumb), so image/thumb responses are immutable for a year.
# "private" because the gallery is the user's own data behind auth.
_SNAPSHOT_CACHE_CONTROL = "private, max-age=31536000, immutable"


def _snapshot_file_response(
    request: Request, snapshot_id: str, kind: str, path: Path, media: str
) -> Response:
    stat = path.stat()
    etag = f'"{snapshot_id}-{kind}-{stat.st_size}-{stat.st_mtime_ns}"'
    headers = {"Cache-Control": _SNAPSHOT_CACHE_CONTROL, "ETag": etag}
    if_none_match = request.headers.get("if-none-match", "")
    candidates = [tag.strip().removeprefix("W/") for tag in if_none_match.split(",")]
    if etag in candidates or "*" in candidates:
        return Response(status_code=304, headers=headers)
    return FileResponse(path, media_type=media, headers=headers)


@app.get("/api/snapshots/{snapshot_id}/image")
def api_snapshot_image(snapshot_id: str, request: Request) -> Response:
    found = get_snapshot(snapshot_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    record, image_path = found
    media = "image/jpeg" if record["format"] == "jpeg" else "image/png"
    return _snapshot_file_response(request, snapshot_id, "image", image_path, media)


@app.get("/api/snapshots/{snapshot_id}/thumb")
def api_snapshot_thumb(snapshot_id: str, request: Request) -> Response:
    found = get_snapshot_thumb(snapshot_id)
    if found is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    record, path, is_thumb = found
    if is_thumb:
        return _snapshot_file_response(request, snapshot_id, "thumb", path, "image/jpeg")
    # Legacy snapshot without a thumb: serve the original so the grid
    # still renders; the client backfills a thumb from the loaded img.
    media = "image/jpeg" if record["format"] == "jpeg" else "image/png"
    return _snapshot_file_response(request, snapshot_id, "image", path, media)


@app.post("/api/snapshots/{snapshot_id}/thumb")
async def api_backfill_snapshot_thumb(
    snapshot_id: str, file: UploadFile = File(...)
) -> dict[str, Any]:
    thumb_bytes = await file.read(MAX_THUMB_BYTES + 1)
    try:
        record = save_snapshot_thumb(snapshot_id, thumb_bytes)
    except SnapshotError as exc:
        status = 413 if "too large" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc))
    if record is None:
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return {"snapshot": record}


@app.delete("/api/snapshots/{snapshot_id}")
def api_delete_snapshot(snapshot_id: str) -> dict[str, Any]:
    if not delete_snapshot(snapshot_id):
        raise HTTPException(status_code=404, detail="Snapshot not found")
    return {"ok": True}


# ---------------------------------------------------------------- share menu
# Stage export copies under data/shares/<id>/ (app/share.py) so the OS
# clipboard can carry file references and Reveal can select a real
# file. Auth middleware covers every /api/* route; clients address a
# staged share by server ID (+ file index) only — never by path.

class ShareStageRequest(BaseModel):
    kind: str  # trail | trails | trip | snapshot
    trail_id: int | None = None
    trail_ids: list[int] | None = None
    trip_id: int | None = None
    snapshot_id: str | None = None
    fmt: str | None = None
    date_prefix: bool = True
    combined: bool = True


def _share_payload(
    manifest: dict[str, Any], paths: list[Path] | None = None
) -> dict[str, Any]:
    from app.share import get_staged_share, share_capabilities
    from app.share_link import public_reusable_links

    resolved_paths = paths
    if resolved_paths is None:
        found = get_staged_share(str(manifest.get("share_id") or ""))
        resolved_paths = found[1] if found else []
    existing = (
        public_reusable_links(manifest, resolved_paths)
        if resolved_paths
        else {"exact": [], "older": []}
    )
    return {
        "share": manifest,
        "capabilities": share_capabilities(),
        "existing_links": existing,
    }


def _stage_or_http(
    items: list[tuple[str, bytes]], title: str, subject: str | None = None
) -> dict[str, Any]:
    from app.share import ShareError, stage_share_files

    try:
        return _share_payload(stage_share_files(items, title=title, subject=subject))
    except ShareError as exc:
        status = 413 if "too large" in str(exc) or "limited" in str(exc) else 400
        raise HTTPException(status_code=status, detail=str(exc))


@app.get("/api/share/capabilities")
def api_share_capabilities() -> dict[str, Any]:
    from app.share import share_capabilities

    return share_capabilities()


@app.post("/api/share/stage")
def api_share_stage(req: ShareStageRequest) -> dict[str, Any]:
    kind = (req.kind or "").strip().lower()
    if kind == "trail":
        if not req.trail_id:
            raise HTTPException(status_code=400, detail="trail_id is required")
        trail = get_trail_by_id(req.trail_id, include_geojson=False)
        if not trail:
            raise HTTPException(status_code=404, detail="Trail not found")
        path = Path(trail["file_path"])
        if not path.exists():
            raise HTTPException(status_code=404, detail="GPX file missing on disk")
        chosen = (req.fmt or load_settings().preferred_export_format or "gpx").lower().strip()
        if chosen not in ("gpx", "kml", "geojson"):
            raise HTTPException(status_code=400, detail="Format must be gpx, kml, or geojson")
        stem = Path(trail["filename"]).stem or trail["name"]
        if chosen == "gpx":
            from app.trips import flatten_gpx_for_external_export

            data = flatten_gpx_for_external_export(path.read_bytes())
        else:
            from app.formats import export_gpx_as_geojson, export_gpx_as_kml

            raw = path.read_bytes()
            data = (
                export_gpx_as_kml(raw, trail["name"])
                if chosen == "kml"
                else export_gpx_as_geojson(raw, trail["name"])
            )
            if isinstance(data, str):
                data = data.encode("utf-8")
        return _stage_or_http(
            [(f"{stem}.{chosen}", data)],
            trail["name"],
            subject=f"trail:{req.trail_id}:{chosen}",
        )
    if kind == "trails":
        raw_ids = [int(i) for i in (req.trail_ids or []) if i]
        seen_ids: set[int] = set()
        ordered_ids = [i for i in raw_ids if not (i in seen_ids or seen_ids.add(i))]
        if not ordered_ids:
            raise HTTPException(status_code=400, detail="trail_ids is required")
        chosen = (req.fmt or load_settings().preferred_export_format or "gpx").lower().strip()
        if chosen not in ("gpx", "kml", "geojson"):
            raise HTTPException(status_code=400, detail="Format must be gpx, kml, or geojson")
        from app.formats import export_gpx_as_geojson, export_gpx_as_kml
        from app.trips import flatten_gpx_for_external_export

        items: list[tuple[str, bytes]] = []
        used_names: set[str] = set()
        first_name = ""
        for tid in ordered_ids:
            trail = get_trail_by_id(tid, include_geojson=False)
            if not trail:
                continue
            path = Path(trail["file_path"])
            if not path.exists():
                continue
            raw = path.read_bytes()
            if chosen == "gpx":
                data = flatten_gpx_for_external_export(raw)
            else:
                converted = (
                    export_gpx_as_kml(raw, trail["name"])
                    if chosen == "kml"
                    else export_gpx_as_geojson(raw, trail["name"])
                )
                data = converted.encode("utf-8") if isinstance(converted, str) else converted
            stem = Path(trail["filename"]).stem or trail["name"] or f"trail-{tid}"
            fname = f"{stem}.{chosen}"
            if fname.lower() in used_names:
                n_dup = 2
                while f"{stem} ({n_dup}).{chosen}".lower() in used_names:
                    n_dup += 1
                fname = f"{stem} ({n_dup}).{chosen}"
            used_names.add(fname.lower())
            if not first_name:
                first_name = trail["name"]
            items.append((fname, data))
        if not items:
            raise HTTPException(status_code=404, detail="No matching trail files found on disk")
        title = first_name if len(items) == 1 else f"FindTrails ({len(items)} trails)"
        subj = (
            f"trail:{ordered_ids[0]}:{chosen}"
            if len(items) == 1
            else f"trails:{','.join(str(i) for i in sorted(ordered_ids))}:{chosen}"
        )
        return _stage_or_http(items, title, subject=subj)
    if kind == "trip":
        if not req.trip_id:
            raise HTTPException(status_code=400, detail="trip_id is required")
        trip = _trip_or_404(req.trip_id)
        if not trip["trails"]:
            raise HTTPException(status_code=400, detail="This trip has no trails yet")
        if req.combined:
            from app.trips import build_trip_combined_gpx_bytes

            try:
                xml_bytes, clean_title, _meta = build_trip_combined_gpx_bytes(
                    req.trip_id, plan_name=trip["name"], single_segment=True
                )
            except ValueError as exc:
                raise HTTPException(status_code=400, detail=str(exc))
            return _stage_or_http(
                [(f"{clean_title}.gpx", xml_bytes)],
                trip["name"],
                subject=f"trip:{req.trip_id}:combined",
            )
        items: list[tuple[str, bytes]] = []
        missing = 0
        for member in trip["trails"]:
            payload = _trip_member_payload(trip, member, req.date_prefix)
            if payload is None:
                missing += 1
                continue
            items.append(payload)
        if not items:
            raise HTTPException(status_code=404, detail="No matching trail files found on disk")
        out = _stage_or_http(
            items,
            trip["name"],
            subject=f"trip:{req.trip_id}:files:{int(bool(req.date_prefix))}",
        )
        if missing:
            out["missing"] = missing
        return out
    if kind == "snapshot":
        if not req.snapshot_id:
            raise HTTPException(status_code=400, detail="snapshot_id is required")
        found = get_snapshot(req.snapshot_id)
        if found is None:
            raise HTTPException(status_code=404, detail="Snapshot not found")
        record, image_path = found
        ext = "jpg" if record["format"] == "jpeg" else "png"
        base = record.get("fileBase") or "findtrails-map"
        return _stage_or_http(
            [(f"{base}-snapshot.{ext}", image_path.read_bytes())],
            record.get("title") or "Map Snapshot",
            subject=f"snapshot:{req.snapshot_id}",
        )
    raise HTTPException(status_code=400, detail="kind must be trail, trip, or snapshot")


@app.post("/api/share/stage-snapshot")
async def api_share_stage_snapshot(
    file: UploadFile = File(...),
    name: str = Form("findtrails-map-snapshot.png"),
    title: str = Form("Map Snapshot"),
) -> dict[str, Any]:
    """Stage an unsaved snapshot-modal capture for Copy file / Reveal.

    The bytes are sniffed (PNG/JPEG) and capped like gallery saves;
    the client filename is sanitized by the staging layer.
    """
    from app.snapshots import sniff_image_format

    image = await file.read(MAX_SNAPSHOT_BYTES + 1)
    if len(image) > MAX_SNAPSHOT_BYTES:
        raise HTTPException(status_code=413, detail="Snapshot image too large (20 MB max)")
    fmt = sniff_image_format(image)
    if fmt is None:
        raise HTTPException(status_code=400, detail="Snapshot must be a PNG or JPEG image")
    ext = "jpg" if fmt == "jpeg" else "png"
    stem = Path(name or "findtrails-map-snapshot").stem
    return _stage_or_http([(f"{stem}.{ext}", image)], title)


def _staged_or_404(share_id: str):
    from app.share import get_staged_share

    found = get_staged_share(share_id)
    if found is None:
        raise HTTPException(
            status_code=404,
            detail="This share has expired — open the Share menu again.",
        )
    return found


@app.get("/api/share/{share_id}/files/{index}")
def api_share_file(share_id: str, index: int) -> Response:
    manifest, paths = _staged_or_404(share_id)
    if index < 0 or index >= len(paths):
        raise HTTPException(status_code=404, detail="Shared file not found")
    entry = manifest["files"][index]
    return FileResponse(
        path=str(paths[index]),
        media_type=entry["content_type"],
        filename=entry["name"],
    )


@app.post("/api/share/{share_id}/copy")
def api_share_copy(share_id: str) -> dict[str, Any]:
    from app.share import ShareError, copy_files_to_clipboard, share_capabilities

    manifest, paths = _staged_or_404(share_id)
    try:
        copy_files_to_clipboard(paths)
    except ShareError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    caps = share_capabilities()
    return {
        "status": "copied",
        "count": len(paths),
        "names": [f["name"] for f in manifest["files"]],
        "paste_hint": caps["paste_hint"],
    }


@app.post("/api/share/{share_id}/reveal")
def api_share_reveal(share_id: str) -> dict[str, Any]:
    from app.share import ShareError, reveal_files

    manifest, paths = _staged_or_404(share_id)
    try:
        reveal_files(paths)
    except ShareError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    return {"status": "revealed", "count": len(paths)}


class ShareLinkRequest(BaseModel):
    expiry_hours: int = 72
    confirm: bool = False
    force_new: bool = False


@app.post("/api/share/{share_id}/link")
def api_share_link(share_id: str, req: ShareLinkRequest) -> dict[str, Any]:
    """Upload a staged share to a free no-account host (or reuse a live exact match); return link+QR.

    Explicit consent only: the UI consent dialog sets confirm=true
    after disclosing the third-party upload, anyone-with-link
    access, expiry, and GPS contents. Never called silently.
    """
    if not req.confirm:
        raise HTTPException(
            status_code=400,
            detail="Share-link upload requires explicit confirmation.",
        )
    manifest, paths = _staged_or_404(share_id)
    from app.share import ShareError
    from app.share_link import create_or_reuse_share_link

    try:
        return create_or_reuse_share_link(
            manifest, paths, expiry_h=req.expiry_hours, force_new=req.force_new
        )
    except ShareError as exc:
        status = 413 if "Too large" in str(exc) else 502
        raise HTTPException(status_code=status, detail=str(exc))


@app.get("/api/share/links")
def api_list_share_links(
    subject_prefix: str = Query(default=""),
) -> dict[str, Any]:
    from app.share_link import list_active_links

    return {"links": list_active_links(subject_prefix=subject_prefix)}


@app.post("/api/share/links/{link_id}/verify")
def api_verify_share_link(link_id: str) -> dict[str, Any]:
    from app.share_link import verify_or_forget_link

    return verify_or_forget_link(link_id)


@app.delete("/api/share/links/{link_id}")
def api_forget_share_link(link_id: str) -> dict[str, Any]:
    from app.share_link import forget_link

    return {"status": "forgotten", "deleted": forget_link(link_id)}
