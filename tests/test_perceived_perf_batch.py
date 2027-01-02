"""Perceived-performance Batch C+D regression tests.

Covers: profile/editable (path, mtime, size) caches, versioned
immutable static + index 304, Explore pre-serialized bundle bytes,
gzip LAN auto-enable + glyph PBF, tile browser max-age/ETag,
load_settings mtime cache, snapshot list cache, export-zip IN query,
downloads/status watcher split, and frontend wiring (debounce,
optimistic edits, prefetch, polling backoff, flights). All offline.
"""
from __future__ import annotations

import asyncio
import gzip
import json
import re
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
CSS = (ROOT / "app/static/styles.css").read_text(encoding="utf-8")
TOKEN = "test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}

GPX = b"""<?xml version="1.0"?>
<gpx version="1.1" creator="t" xmlns="http://www.topografix.com/GPX/1/1">
<trk><name>Cache Trail</name><trkseg>
<trkpt lat="33.400" lon="-111.900"><ele>300</ele></trkpt>
<trkpt lat="33.401" lon="-111.900"><ele>320</ele></trkpt>
<trkpt lat="33.402" lon="-111.899"><ele>340</ele></trkpt>
</trkseg></trk></gpx>"""


@pytest.fixture()
def env(tmp_path, monkeypatch):
    import app.database as database
    from app import main
    from app.config import AppSettings

    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    gpx_path = tmp_path / "cache.gpx"
    gpx_path.write_bytes(GPX)
    trail = database.insert_trail(dict(
        name="Cache Trail", filename="cache.gpx", file_path=str(gpx_path),
        country="USA", state="Arizona", source="test", source_id="1",
        source_url="", sha256="c" * 64, distance_km=1.0,
        elevation_gain_m=40.0, elevation_loss_m=0.0, route_type="Loop",
        difficulty="", activities="[]", gpx_date="2026-01-01",
        min_lat=33.4, max_lat=33.402, min_lon=-111.9, max_lon=-111.899,
        center_lat=33.401, center_lon=-111.9, start_lat=33.4,
        start_lon=-111.9, end_lat=33.402, end_lon=-111.899,
        point_count=3, geojson='{"type":"LineString","coordinates":[]}',
    ))
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    settings = AppSettings(trails_dir=str(tmp_path / "trails"))
    monkeypatch.setattr(main, "load_settings", lambda: settings)
    main._PROFILE_CACHE.clear()
    main._EDITABLE_CACHE.clear()
    client = TestClient(main.app, base_url="http://127.0.0.1:8765",
                        raise_server_exceptions=False)
    return client, trail, gpx_path, settings, main


# ---------------------------------------------------------- #5 caches ----

def test_profile_cached_and_pace_change_misses(env, monkeypatch):
    client, trail, _path, settings, _main = env
    import app.gpx_utils as gu

    calls = {"n": 0}
    real = gu.extract_elevation_profile

    def counting(*a, **kw):
        calls["n"] += 1
        return real(*a, **kw)

    monkeypatch.setattr(gu, "extract_elevation_profile", counting)
    url = f"/api/trails/{trail['id']}/profile"
    r1 = client.get(url, headers=AUTH)
    r2 = client.get(url, headers=AUTH)
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert calls["n"] == 1  # second open served from cache
    settings.hike_pace_mph = 4.5  # pace is part of the key
    assert client.get(url, headers=AUTH).status_code == 200
    assert calls["n"] == 2


def test_profile_file_change_misses(env, monkeypatch):
    client, trail, path, _settings, _main = env
    import app.gpx_utils as gu

    calls = {"n": 0}
    real = gu.extract_elevation_profile
    monkeypatch.setattr(
        gu, "extract_elevation_profile",
        lambda *a, **kw: (calls.__setitem__("n", calls["n"] + 1), real(*a, **kw))[1])
    url = f"/api/trails/{trail['id']}/profile"
    client.get(url, headers=AUTH)
    path.write_bytes(GPX.replace(b"340", b"940"))  # size same, mtime moves
    import os
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000_000))
    client.get(url, headers=AUTH)
    assert calls["n"] == 2


def test_editable_cached(env, monkeypatch):
    client, trail, _path, _settings, _main = env
    import gpxpy

    calls = {"n": 0}
    real_parse = gpxpy.parse

    def counting(text, *a, **kw):
        calls["n"] += 1
        return real_parse(text, *a, **kw)

    monkeypatch.setattr(gpxpy, "parse", counting)
    url = f"/api/trails/{trail['id']}/editable"
    r1 = client.get(url, headers=AUTH)
    r2 = client.get(url, headers=AUTH)
    assert r1.status_code == r2.status_code == 200
    assert r1.json() == r2.json()
    assert calls["n"] == 1


# ------------------------------------------------- #7 versioned static ----

def test_index_conditional_and_versioned_assets(env):
    client, _trail, _path, _settings, _main = env
    res = client.get("/")
    assert res.status_code == 200
    assert "__FT_ASSET_TOKEN__" not in res.text
    m = re.search(r"/static/app\.js\?v=([\w.-]+)", res.text)
    assert m, "app.js must carry the asset token"
    token = m.group(1)
    from app.version import APP_VERSION
    assert token.startswith(APP_VERSION + "-")
    etag = res.headers["etag"]
    again = client.get("/", headers={"If-None-Match": etag})
    assert again.status_code == 304 and again.content == b""

    versioned = client.get(f"/static/app.js?v={token}")
    assert versioned.status_code == 200
    assert versioned.headers["cache-control"] == \
        "private, max-age=31536000, immutable"
    # Unversioned and stale-token requests still revalidate.
    assert client.get("/static/app.js").headers["cache-control"] == "no-cache"
    assert client.get("/static/app.js?v=0.0.0-stale") \
        .headers["cache-control"] == "no-cache"
    # Glyphs get a month, not immutability.
    glyph = client.get("/static/vendor/fonts/Noto Sans Regular/0-255.pbf")
    assert glyph.headers["cache-control"] == "private, max-age=2592000"


def test_asset_token_changes_with_file_stat(env, monkeypatch, tmp_path):
    _client, _trail, _path, _settings, main = env
    before = main._asset_token()
    assert main._asset_token() == before  # stable while files unchanged
    # A same-version rebuild (mtime/size change) must rotate the token
    # so immutable caching can never pin a stale app.js.
    fake = tmp_path / "static"
    (fake / "vendor/maplibre").mkdir(parents=True)
    for rel in main._SHELL_ASSETS:
        (fake / rel).write_text("x")
    monkeypatch.setattr(main, "STATIC_DIR", fake)
    main._ASSET_TOKEN_CACHE.clear()
    rotated = main._asset_token()
    assert rotated != before
    (fake / "app.js").write_text("changed contents, new size")
    assert main._asset_token() != rotated


# ------------------------------------------------------ #13 explore ----

def test_explore_bundle_bytes_match_dict_and_cache_flag(env):
    _client, _trail, _path, _settings, _main = env
    from app import explore

    explore._EXPLORE_BUNDLE_CACHE.clear()
    explore._EXPLORE_BUNDLE_BYTES_CACHE.clear()
    bbox = (33.3, 33.6, -112.2, -111.9)
    first = json.loads(explore.get_cached_explore_bbox_bytes(*bbox, zoom=12))
    second = json.loads(explore.get_cached_explore_bbox_bytes(*bbox, zoom=12))
    assert first["response_cache"] is False
    assert second["response_cache"] is True
    assert first["geojson"] == second["geojson"]
    # Endpoint serves the same payload.
    client = env[0]
    res = client.get(
        "/api/explore/cached?south=33.3&north=33.6&west=-112.2&east=-111.9&zoom=12",
        headers=AUTH)
    assert res.status_code == 200
    assert res.json()["response_cache"] is True


# ---------------------------------------------------------- #15 gzip ----

def _run_gzip_middleware(scope_extra, path="/api/trails", ctype="application/json",
                         enabled=False):
    from app.http_gzip import ConditionalGZipMiddleware

    sent = []
    body = b"x" * 5000

    async def app(scope, receive, send):
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", ctype.encode()),
                                (b"content-length", str(len(body)).encode())]})
        await send({"type": "http.response.body", "body": body})

    async def collect(m):
        sent.append(m)

    mw = ConditionalGZipMiddleware(app, enabled_getter=lambda: enabled,
                                   minimum_size=1024, compresslevel=1)
    scope = {"type": "http", "path": path,
             "headers": [(b"accept-encoding", b"gzip")], **scope_extra}
    asyncio.run(mw(scope, None, collect))
    return sent, body


def test_gzip_auto_only_for_non_loopback_clients():
    # LAN client: auto-enabled even with the settings toggle off.
    sent, body = _run_gzip_middleware({"client": ("192.168.1.50", 1234)})
    assert dict(sent[0]["headers"])[b"content-encoding"] == b"gzip"
    assert gzip.decompress(sent[1]["body"]) == body
    # Loopback: stays off (localhost rule), toggle off.
    sent, body = _run_gzip_middleware({"client": ("127.0.0.1", 1234)})
    assert b"content-encoding" not in dict(sent[0]["headers"])
    assert sent[1]["body"] == body
    # Unknown/test client: safe default off.
    sent, _ = _run_gzip_middleware({})
    assert b"content-encoding" not in dict(sent[0]["headers"])


def test_gzip_pbf_compresses_other_octet_stream_does_not():
    sent, body = _run_gzip_middleware(
        {"client": ("192.168.1.50", 1)},
        path="/static/vendor/fonts/Noto Sans Regular/0-255.pbf",
        ctype="application/octet-stream")
    assert dict(sent[0]["headers"])[b"content-encoding"] == b"gzip"
    sent, body = _run_gzip_middleware(
        {"client": ("192.168.1.50", 1)},
        path="/api/trails/1/download", ctype="application/octet-stream")
    assert b"content-encoding" not in dict(sent[0]["headers"])


# ---------------------------------------------------------- #16 tiles ----

def test_tile_browser_max_age_and_etag(tmp_path):
    from app.tile_cache import TileCache

    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
    transport = httpx.MockTransport(lambda req: httpx.Response(
        200, content=png,
        headers={"content-type": "image/png", "etag": '"upstream-1"'}))
    cache = TileCache(tmp_path)
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    status, _b, _c, state, max_age, etag = asyncio.run(
        cache.get_tile("opentopo", 10, 100, 200, **kw))
    assert (status, state) == (200, "miss")
    # Browser max-age mirrors the 14-day source TTL, not a flat day.
    assert max_age > 13 * 86400
    assert etag == '"upstream-1"'
    status, _b, _c, state, max_age2, etag2 = asyncio.run(
        cache.get_tile("opentopo", 10, 100, 200, **kw))
    assert state == "hit" and etag2 == etag and 0 < max_age2 <= max_age


def test_tile_endpoint_304_on_if_none_match(env, monkeypatch):
    client, _trail, _path, _settings, main = env

    async def fake_get_tile(*a, **kw):
        return 200, b"pngbytes", "image/png", "hit", 604800, '"tile-etag"'

    monkeypatch.setattr(main.tile_cache, "get_tile", fake_get_tile)
    res = client.get("/api/tiles/osm/3/1/2.png", headers=AUTH)
    assert res.status_code == 200
    assert res.headers["cache-control"] == "private, max-age=604800"
    assert res.headers["etag"] == '"tile-etag"'
    res2 = client.get("/api/tiles/osm/3/1/2.png",
                      headers={**AUTH, "If-None-Match": '"tile-etag"'})
    assert res2.status_code == 304 and res2.content == b""


# ----------------------------------------------------------- #19 misc ----

def test_load_settings_mtime_cache(tmp_path, monkeypatch):
    import app.config as config

    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_FILE", tmp_path / "settings.json")
    config._SETTINGS_CACHE = None
    first = config.load_settings()
    first.hike_pace_mph = 9.9  # mutating the copy must not poison cache
    assert config.load_settings().hike_pace_mph != 9.9
    # External edit is picked up via mtime/size key.
    data = json.loads((tmp_path / "settings.json").read_text())
    data["hike_pace_mph"] = 4.25
    (tmp_path / "settings.json").write_text(json.dumps(data))
    assert config.load_settings().hike_pace_mph == 4.25
    # Corrupt file: warning + defaults, never cached as good.
    (tmp_path / "settings.json").write_text("{not json")
    config.load_settings()
    assert "corrupt" in config.settings_load_warning()


def test_snapshot_list_cache_invalidation(tmp_path, monkeypatch):
    import app.snapshots as snapshots

    monkeypatch.setattr(snapshots, "SNAPSHOTS_DIR", tmp_path / "snaps")
    snapshots._invalidate_list_cache()
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    a = snapshots.save_snapshot(png, {"title": "A"})
    assert snapshots.list_snapshots()["total"] == 1
    b = snapshots.save_snapshot(png, {"title": "B"})
    listing = snapshots.list_snapshots()
    assert listing["total"] == 2
    assert snapshots.delete_snapshot(a["id"])
    listing = snapshots.list_snapshots()
    assert listing["total"] == 1 and listing["items"][0]["id"] == b["id"]
    # Mutating a returned record must not poison the cache.
    listing["items"][0]["title"] = "hacked"
    assert snapshots.list_snapshots()["items"][0]["title"] == "B"


def test_export_zip_and_batch_fetch(env):
    client, trail, _path, _settings, _main = env
    import app.database as database

    by_id = database.get_trails_by_ids([trail["id"], 999999])
    assert list(by_id) == [trail["id"]]
    assert database.get_trails_by_ids([]) == {}
    res = client.post("/api/trails/export-zip", headers=AUTH,
                      json={"trail_ids": [trail["id"], trail["id"], 999999]})
    assert res.status_code == 200
    assert res.headers["x-findtrails-export-count"] == "1"


def test_downloads_status_carries_watcher(env):
    client = env[0]
    res = client.get("/api/downloads/status", headers=AUTH)
    assert res.status_code == 200
    assert "watcher" in res.json() and "counts" in res.json()


# ------------------------------------------------------ frontend wiring ----

def test_frontend_debounce_and_discover_no_refit():
    assert "function debounce120" in JS
    for el in ("results-filter", "ideas-filter"):
        assert f'getElementById("{el}").addEventListener("input", debounce120' in JS
    assert "_devFilterInput.addEventListener(\"input\", debounce120" in JS
    assert "_stravaFilterIn.addEventListener(\"input\", debounce120" in JS
    # Discover fits only on explicit action.
    assert "function renderPrefetchResults({ fitMap = false } = {})" in JS
    assert "renderPrefetchResults({ fitMap: true })" in JS
    assert "if (fitMap && hoveredKey === null && pts.length)" in JS


def test_frontend_optimistic_and_prefetch():
    assert "async function _removeTripTrail" in JS
    assert "renderTripDetail(false); // member edit: never refit" in JS
    assert "Reorder not saved" in JS and "Rating not saved" in JS
    assert "function _paintStars" in JS
    assert "scheduleProfilePrefetch" in JS
    assert "fetchTrailProfile" in JS
    # Delegated rows, not per-row listeners in the renders.
    assert 'listEl.addEventListener("click"' in JS
    assert 'tbody.addEventListener("click"' in JS


def test_frontend_flights_spinner_polling():
    assert "duration: motionDuration(850)" not in JS
    # Left-list selection syncs callout + details inspector + drawer.
    assert "showSelectedTrailCallout(t);" in JS
    assert "showTrailPopup(t, {" in JS
    assert "openMainElevationDrawer(t);" in JS
    assert "terrain-loading" in JS and ".map-btn.terrain-loading" in CSS
    assert "content-visibility: auto" in CSS
    assert "function startPollingLoops" in JS
    assert "document.hidden" in JS
    assert "setInterval(checkServerHeartbeat" not in JS
    assert "setInterval(pollQueue" not in JS
