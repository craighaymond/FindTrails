"""Passive tile cache tests: permitted sources only, policy TTLs, LRU.

All offline: upstream is an httpx MockTransport counting calls.
"""
from __future__ import annotations

import asyncio
import time

import httpx
import pytest
from fastapi.testclient import TestClient

from app.tile_cache import (
    NON_CACHEABLE_SOURCES,
    TILE_SOURCES,
    TileCache,
    compute_ttl,
    validate_tile_coords,
)

PNG = b"\x89PNG\r\n\x1a\n" + b"\x00" * 64
TOKEN = "test-token-0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def run(coro):
    return asyncio.run(coro)


def make_transport(handler):
    calls = []

    def _handler(request):
        calls.append(request)
        return handler(request, len(calls))

    return httpx.MockTransport(_handler), calls


def ok_tile(headers=None):
    return lambda req, n: httpx.Response(
        200, content=PNG, headers={"content-type": "image/png", **(headers or {})})


# ------------------------------------------------------------- registry ----

def test_registry_policy():
    assert set(TILE_SOURCES) == {"osm", "opentopo", "terrarium", "blm"}
    for banned in ("esri", "satellite", "rainviewer", "radar"):
        assert banned in NON_CACHEABLE_SOURCES
        assert banned not in TILE_SOURCES
    assert TILE_SOURCES["osm"].concurrency == 2
    assert TILE_SOURCES["osm"].min_ttl == 7 * 86400
    assert "{z}/{y}/{x}" in TILE_SOURCES["blm"].template  # ArcGIS ordering


def test_coord_validation():
    osm = TILE_SOURCES["osm"]
    assert validate_tile_coords(osm, 0, 0, 0)
    assert validate_tile_coords(osm, 19, 2**19 - 1, 0)
    assert not validate_tile_coords(osm, 20, 0, 0)
    assert not validate_tile_coords(osm, 3, 8, 0)
    assert not validate_tile_coords(osm, 3, 0, -1)
    assert not validate_tile_coords(TILE_SOURCES["blm"], 14, 0, 0)


def test_ttl_policy():
    now = time.time()
    osm, topo = TILE_SOURCES["osm"], TILE_SOURCES["opentopo"]
    # OSM floor: shorter upstream max-age is raised to 7 days.
    assert compute_ttl(osm, httpx.Headers({"cache-control": "max-age=3600"}), now) == 7 * 86400
    # Longer upstream max-age honoured.
    assert compute_ttl(osm, httpx.Headers({"cache-control": "max-age=2592000"}), now) == 2592000
    # Stricter upstream caps the default for non-floor sources.
    assert compute_ttl(topo, httpx.Headers({"cache-control": "max-age=3600"}), now) == 3600
    # No headers -> per-source default.
    assert compute_ttl(topo, httpx.Headers({}), now) == 90 * 86400
    assert compute_ttl(TILE_SOURCES["terrarium"], httpx.Headers({}), now) == 180 * 86400
    assert compute_ttl(TILE_SOURCES["blm"], httpx.Headers({}), now) == 180 * 86400


# --------------------------------------------------------------- caching ----

def test_cache_hit_avoids_upstream_and_sends_ua(tmp_path):
    cache = TileCache(tmp_path)
    transport, calls = make_transport(ok_tile())
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    s1 = run(cache.get_tile("osm", 10, 100, 200, **kw))
    s2 = run(cache.get_tile("osm", 10, 100, 200, **kw))
    assert s1[0] == s2[0] == 200 and s1[1] == PNG == s2[1]
    assert (s1[3], s2[3]) == ("miss", "hit")
    assert len(calls) == 1
    ua = calls[0].headers["user-agent"]
    assert ua.startswith("FindTrails/") and "github.com/craighaymond/FindTrails" in ua
    assert "no-cache" not in (calls[0].headers.get("cache-control") or "")
    assert cache.stats() == {"tiles": 1, "bytes": len(PNG)}


def test_toggle_off_passes_through_without_storing(tmp_path):
    cache = TileCache(tmp_path)
    transport, calls = make_transport(ok_tile())
    kw = dict(enabled=False, cap_bytes=10_000_000, transport=transport)
    for _ in range(2):
        status, body, _, state, _ma, _et = run(cache.get_tile("opentopo", 5, 1, 2, **kw))
        assert (status, body, state) == (200, PNG, "passthrough")
    assert len(calls) == 2
    assert cache.stats()["tiles"] == 0


def _expire(cache, source="osm", z=10, x=100, y=200):
    import sqlite3
    with sqlite3.connect(cache.root / "index.db") as conn:
        conn.execute("UPDATE tiles SET expires_at=? WHERE source=? AND z=? AND x=? AND y=?",
                     (time.time() - 1, source, z, x, y))


def test_stale_served_on_upstream_error_and_404_respected(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile({"etag": '"abc"'}))
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    async def seed():
        await cache.get_tile("osm", 10, 100, 200, **kw)
        await cache.flush_background()
    run(seed())
    _expire(cache)
    down, calls = make_transport(lambda req, n: (_ for _ in ()).throw(
        httpx.ConnectError("offline", request=req)))
    status, body, _, state, _ma, _et = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10_000_000, transport=down))
    assert (status, body, state) == (200, PNG, "stale")
    assert calls[0].headers.get("if-none-match") == '"abc"'  # conditional revalidation
    gone, _ = make_transport(lambda req, n: httpx.Response(404))
    # SWR: stale served immediately; background revalidation sees the
    # 404 and drops the entry (upstream deletion still respected).
    async def gone_go():
        r = await cache.get_tile("osm", 10, 100, 200, enabled=True,
                                 cap_bytes=10_000_000, transport=gone)
        await cache.flush_background()
        return r
    status, body, _, state, _ma, _et = run(gone_go())
    assert (status, body, state) == (200, PNG, "stale")
    assert cache.stats()["tiles"] == 0  # upstream deletion respected


def test_revalidation_304_refreshes(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile({"etag": '"abc"'}))
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    async def seed():
        await cache.get_tile("osm", 10, 100, 200, **kw)
        await cache.flush_background()
    run(seed())
    _expire(cache)
    not_mod, _ = make_transport(lambda req, n: httpx.Response(
        304, headers={"cache-control": "max-age=86400"}))
    async def reval_go():
        r = await cache.get_tile("osm", 10, 100, 200, enabled=True,
                                 cap_bytes=10_000_000, transport=not_mod)
        await cache.flush_background()
        return r
    status, body, _, state, _ma, _et = run(reval_go())
    # SWR serves stale now; background 304 refreshes expiry.
    assert (status, body, state) == (200, PNG, "stale")
    # Fresh again: next call is a hit with no upstream.
    boom, calls = make_transport(lambda req, n: httpx.Response(500))
    _, _, _, state, _ma, _et = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10_000_000, transport=boom))
    assert state == "hit" and not calls


def test_error_and_non_image_and_oversized_not_cached(tmp_path):
    cache = TileCache(tmp_path)
    kw = dict(enabled=True, cap_bytes=10_000_000)
    html, _ = make_transport(lambda req, n: httpx.Response(
        200, content=b"<html>nope</html>", headers={"content-type": "text/html"}))
    assert run(cache.get_tile("osm", 1, 0, 0, transport=html, **kw))[0] == 502
    big = b"\x89PNG\r\n\x1a\n" + b"\x00" * (3 * 1024 * 1024)
    huge, _ = make_transport(lambda req, n: httpx.Response(
        200, content=big, headers={"content-type": "image/png"}))
    status, _, _, state, _ma, _et = run(cache.get_tile("osm", 1, 1, 0, transport=huge, **kw))
    assert state == "passthrough"  # served, never stored
    missing, _ = make_transport(lambda req, n: httpx.Response(404))
    assert run(cache.get_tile("osm", 1, 0, 1, transport=missing, **kw))[0] == 404
    assert cache.stats()["tiles"] == 0


def test_lru_eviction_and_clear(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile())
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    for x in range(5):
        run(cache.get_tile("osm", 3, x, 0, **kw))
        time.sleep(0.01)  # distinct last_access ordering
    # Re-touch tile 0 so it is most-recently used.
    run(cache.get_tile("osm", 3, 0, 0, **kw))
    freed = cache.evict_to_cap(len(PNG) * 2)
    assert freed == len(PNG) * 3
    assert cache.stats() == {"tiles": 2, "bytes": len(PNG) * 2}
    assert cache._lookup("osm", 3, 0, 0) is not None  # MRU survives
    assert cache._lookup("osm", 3, 1, 0) is None      # LRU evicted first
    before = cache.clear()
    assert before["tiles"] == 2
    assert cache.stats() == {"tiles": 0, "bytes": 0}
    assert not list((tmp_path / "osm").rglob("*.png")) if (tmp_path / "osm").exists() else True


# ------------------------------------------------------------------ API ----

@pytest.fixture()
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main
    from app.config import AppSettings
    from app.tile_cache import TileCache as TC

    cache = TC(tmp_path / "tiles")
    monkeypatch.setattr(main, "tile_cache", cache)
    settings = AppSettings()
    monkeypatch.setattr(main, "load_settings", lambda: settings.model_copy(deep=True))
    return TestClient(main.app, base_url="http://127.0.0.1:8765",
                      raise_server_exceptions=False), cache, settings


def test_tile_endpoint_auth_and_validation(client):
    c, _, _ = client
    assert c.get("/api/tiles/osm/1/0/0.png").status_code == 401
    assert c.get("/api/tiles/stats").status_code == 401
    # Esri/radar can never be proxied into the cache.
    for src in ("esri", "satellite", "rainviewer"):
        assert c.get(f"/api/tiles/{src}/1/0/0.png", headers=AUTH).status_code == 400
    assert c.get("/api/tiles/osm/99/0/0.png", headers=AUTH).status_code == 400
    assert c.get("/api/tiles/osm/3/8/0.png", headers=AUTH).status_code == 400
    stats = c.get("/api/tiles/stats", headers=AUTH).json()
    assert stats["enabled"] is True and stats["cap_mb"] == 500
    assert stats["sources"] == ["blm", "opentopo", "osm", "terrarium"]


def test_settings_bounds():
    from app.config import AppSettings
    assert AppSettings().tile_cache_enabled is True
    assert AppSettings().tile_cache_max_mb == 500
    with pytest.raises(Exception):
        AppSettings(tile_cache_max_mb=5)
    with pytest.raises(Exception):
        AppSettings(tile_cache_max_mb=99999)


def test_frontend_uses_proxy_and_esri_stays_direct():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "app" / "static" / "app.js").read_text()
    for src in ("osm", "opentopo", "terrarium", "blm"):
        assert f"/api/tiles/{src}/" in js
    for direct in ("tile.openstreetmap.org", "tile.opentopomap.org",
                   "elevation-tiles-prod"):
        assert direct not in js
    # Satellite stays direct-to-Esri (never cached), attribution intact.
    assert "server.arcgisonline.com/ArcGIS/rest/services/World_Imagery" in js
    assert "© OpenTopoMap" in js and "© OpenStreetMap contributors" in js
    assert "onclick=" not in js


# ------------------------------------------------- speed regression fix ----

def test_concurrency_osm_policy_others_parallel():
    assert TILE_SOURCES["osm"].concurrency == 2  # OSM tile policy
    for name in ("opentopo", "terrarium", "blm"):
        assert TILE_SOURCES[name].concurrency == 12


def test_shared_client_reused_across_fetches(tmp_path):
    cache = TileCache(tmp_path)
    transport, calls = make_transport(ok_tile())

    async def go():
        first = cache._client(transport)
        assert cache._client(transport) is first  # pooled, not per-tile
        await cache.get_tile("opentopo", 5, 1, 2, enabled=True,
                             cap_bytes=10**9, transport=transport)
        await cache.get_tile("opentopo", 5, 1, 3, enabled=True,
                             cap_bytes=10**9, transport=transport)
        assert cache._client(transport) is first
        await first.aclose()
    run(go())
    assert len(calls) == 2


def test_parallel_fetch_and_duplicate_dedupe(tmp_path):
    cache = TileCache(tmp_path)
    state = {"cur": 0, "max": 0, "calls": 0}

    async def handler(request):
        state["cur"] += 1
        state["calls"] += 1
        state["max"] = max(state["max"], state["cur"])
        await asyncio.sleep(0.05)
        state["cur"] -= 1
        return httpx.Response(200, content=PNG,
                              headers={"content-type": "image/png"})
    transport = httpx.MockTransport(handler)

    async def go():
        tiles = [(12, 1000 + i, 1500) for i in range(24)]
        # 24 distinct + 6 duplicates of the first tile requested at once
        reqs = tiles + [tiles[0]] * 6
        return await asyncio.gather(*[
            cache.get_tile("opentopo", z, x, y, enabled=True,
                           cap_bytes=10**9, transport=transport)
            for z, x, y in reqs])
    t0 = time.perf_counter()
    results = run(go())
    elapsed = time.perf_counter() - t0
    assert all(r[0] == 200 for r in results)
    assert state["calls"] == 24  # duplicates shared one upstream fetch
    assert state["max"] > 4  # no longer throttled to the old limit of 4
    assert elapsed < 0.45  # 2 waves of 12 x 50ms, not 6 waves of 4


def test_touch_throttled_on_hits(tmp_path):
    cache = TileCache(tmp_path)
    transport, calls = make_transport(ok_tile())
    async def seed():
        await cache.get_tile("opentopo", 5, 1, 2, enabled=True,
                             cap_bytes=10**9, transport=transport)
        await cache.flush_background()
    run(seed())
    entry = cache._lookup("opentopo", 5, 1, 2)
    before = entry["last_access"]
    # Fresh last_access: no SQLite write per hit (DB value unchanged),
    # but the in-memory LRU overlay still records the access.
    cache._touch("opentopo", 5, 1, 2, before)
    with cache._db() as conn:
        db_value = conn.execute(
            "SELECT last_access FROM tiles").fetchone()[0]
    assert db_value == before
    assert cache._lookup("opentopo", 5, 1, 2)["last_access"] >= before
    # Stale last_access (> throttle): touch updates it for LRU
    cache._touch("opentopo", 5, 1, 2, before - 7200)
    assert cache._lookup("opentopo", 5, 1, 2)["last_access"] > before


# ------------------------------------------- black tiles while panning ----

def test_cancelled_queued_tile_never_reaches_upstream(tmp_path):
    """Panning away cancels the browser request; the queued upstream
    fetch must cancel too, or obsolete tiles clog the OSM semaphore
    (concurrency 2) ahead of the tiles now on screen."""
    cache = TileCache(tmp_path)
    started = []

    async def handler(request):
        started.append(str(request.url))
        await asyncio.sleep(0.2)
        return httpx.Response(200, content=PNG,
                              headers={"content-type": "image/png"})
    transport = httpx.MockTransport(handler)
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)

    async def go():
        # Fill both OSM slots, queue a third tile, then pan away.
        keep = [asyncio.ensure_future(cache.get_tile("osm", 12, 100 + i, 200, **kw))
                for i in range(2)]
        await asyncio.sleep(0.05)
        dropped = asyncio.ensure_future(cache.get_tile("osm", 12, 999, 200, **kw))
        await asyncio.sleep(0.05)
        dropped.cancel()
        with pytest.raises(asyncio.CancelledError):
            await dropped
        results = await asyncio.gather(*keep)
        await asyncio.sleep(0.3)  # a leaked queued fetch would fire here
        return results
    results = run(go())
    assert all(r[0] == 200 for r in results)
    assert len(started) == 2
    assert not any("/999/" in u for u in started)


def test_shared_fetch_survives_one_waiter_cancelling(tmp_path):
    cache = TileCache(tmp_path)
    calls = 0

    async def handler(request):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.1)
        return httpx.Response(200, content=PNG,
                              headers={"content-type": "image/png"})
    transport = httpx.MockTransport(handler)
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)

    async def go():
        a = asyncio.ensure_future(cache.get_tile("opentopo", 12, 100, 200, **kw))
        b = asyncio.ensure_future(cache.get_tile("opentopo", 12, 100, 200, **kw))
        await asyncio.sleep(0.02)
        a.cancel()
        with pytest.raises(asyncio.CancelledError):
            await a
        return await b
    result = run(go())
    assert result[0] == 200 and calls == 1


def test_maps_have_near_black_placeholder():
    from pathlib import Path
    js = (Path(__file__).parent.parent / "app" / "static" / "app.js").read_text()
    # One background placeholder per map style (library, discover,
    # explore, preview, editor, trip, group edit): unloaded tiles show the
    # original near-black app background (--bg #0f1419).
    assert js.count('"basemap-placeholder"') == 6
    assert js.count('"background-color": "#0f1419"') == 7
    assert "#dde3e6" not in js
    # No basemap raster layer fades in (fade delays pop-in).
    assert js.count('"raster-fade-duration": 0') >= 18


# ------------------------------------- SWR + write-behind (cache UX) ----

def test_swr_serves_stale_immediately_and_refreshes(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile({"etag": '"abc"'}))
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)
    async def seed():
        await cache.get_tile("osm", 10, 100, 200, **kw)
        await cache.flush_background()
    run(seed())
    _expire(cache)
    new_png = PNG + b"new"
    async def slow_handler(request):
        await asyncio.sleep(0.3)
        return httpx.Response(200, content=new_png, headers={
            "content-type": "image/png", "etag": '"def"'})
    slow = httpx.MockTransport(slow_handler)
    async def go():
        t0 = time.perf_counter()
        r = await cache.get_tile("osm", 10, 100, 200, enabled=True,
                                 cap_bytes=10**9, transport=slow)
        elapsed = time.perf_counter() - t0
        await cache.flush_background()
        r2 = await cache.get_tile("osm", 10, 100, 200, enabled=True,
                                  cap_bytes=10**9, transport=slow)
        return r, elapsed, r2
    (status, body, _, state, max_age, _et), elapsed, r2 = run(go())
    assert (status, body, state) == (200, PNG, "stale")
    assert elapsed < 0.15  # did not wait for 300ms upstream
    assert max_age == 60
    assert r2[1] == new_png and r2[3] == "hit"  # background refreshed


def test_must_revalidate_revalidates_synchronously(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile(
        {"etag": '"abc"', "cache-control": "max-age=3600, must-revalidate"}))
    kw = dict(enabled=True, cap_bytes=10**9, transport=transport)
    async def seed():
        await cache.get_tile("osm", 10, 100, 200, **kw)
        await cache.flush_background()
    run(seed())
    _expire(cache)
    gone, _ = make_transport(lambda req, n: httpx.Response(404))
    status, _, _, _, _ma, _et = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10**9, transport=gone))
    assert status == 404  # no stale serving when upstream forbids it
    assert cache.stats()["tiles"] == 0


def test_write_behind_miss_does_not_await_disk(tmp_path, monkeypatch):
    cache = TileCache(tmp_path)
    real_store = cache._store
    def slow_store(*a, **k):
        time.sleep(0.3)
        return real_store(*a, **k)
    monkeypatch.setattr(cache, "_store", slow_store)
    transport, calls = make_transport(ok_tile())
    async def go():
        t0 = time.perf_counter()
        r = await cache.get_tile("opentopo", 5, 1, 2, enabled=True,
                                 cap_bytes=10**9, transport=transport)
        elapsed = time.perf_counter() - t0
        # Immediate re-request: pending overlay hit, no second fetch.
        r2 = await cache.get_tile("opentopo", 5, 1, 2, enabled=True,
                                  cap_bytes=10**9, transport=transport)
        await cache.flush_background()
        return r, elapsed, r2
    r, elapsed, r2 = run(go())
    assert r[3] == "miss" and elapsed < 0.15  # disk write not awaited
    assert r2[3] == "hit" and len(calls) == 1
    assert cache.stats() == {"tiles": 1, "bytes": len(PNG)}


def test_tile_cache_size_setting_default_and_revert_button():
    from pathlib import Path
    root = Path(__file__).parent.parent
    html = (root / "app" / "static" / "index.html").read_text()
    js = (root / "app" / "static" / "app.js").read_text()
    # User-settable in Settings, default 500 MB, bounded 10..10240.
    assert 'id="set-tile-cache-max-mb"' in html
    assert 'min="10" max="10240"' in html
    assert "s.tile_cache_max_mb ?? 500" in js
    # Small revert-to-default button resets the field to 500.
    assert 'id="btn-tile-cache-default"' in html
    assert "Default (500 MB)" in html
    assert 'getElementById("btn-tile-cache-default")' in js
    assert "input.value = 500" in js


def test_clear_cached_trails_and_tiles_are_distinct(client, monkeypatch, tmp_path):
    """Each clear touches one category only (Craig, 2026-12-30)."""
    from pathlib import Path

    from app import database

    c, cache, _ = client
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    with database._connect() as conn:
        conn.execute(
            "INSERT INTO discovered_cache (cache_key, source, source_id,"
            " source_label, name, min_lat, max_lat, min_lon, max_lon,"
            " start_lat, start_lon, geojson, cached_at)"
            " VALUES ('k1','osm','1','OSM','Cached Trail',33,34,-112,-111,"
            " 33,-112,'{}','2026-12-30T00:00:00+00:00')")
    transport, _ = make_transport(ok_tile())
    run(cache.get_tile("osm", 3, 1, 2, enabled=True,
                       cap_bytes=10_000_000, transport=transport))
    run(cache.flush_background())
    assert cache.stats()["tiles"] == 1

    # Clearing cached trails leaves cached map tiles intact.
    res = c.delete("/api/cache", headers=AUTH)
    assert res.status_code == 200
    assert res.json() == {"cleared": 1}
    assert cache.stats()["tiles"] == 1

    # Reseed a cached trail; clearing tiles leaves it intact.
    with database._connect() as conn:
        conn.execute(
            "INSERT INTO discovered_cache (cache_key, source, source_id,"
            " source_label, name, min_lat, max_lat, min_lon, max_lon,"
            " start_lat, start_lon, geojson, cached_at)"
            " VALUES ('k2','osm','2','OSM','Cached Trail 2',33,34,-112,-111,"
            " 33,-112,'{}','2026-12-30T00:00:00+00:00')")
    res = c.delete("/api/tiles/cache", headers=AUTH)
    assert res.status_code == 200
    assert res.json()["tiles_cleared"] == 1
    assert cache.stats() == {"tiles": 0, "bytes": 0}
    assert c.get("/api/cache/stats", headers=AUTH).json()["total_cached"] == 1

    # Button names/confirmations match the distinct scope.
    root = Path(__file__).parent.parent
    html = (root / "app" / "static" / "index.html").read_text()
    js = (root / "app" / "static" / "app.js").read_text()
    assert "Clear Cached Map Tiles" in html
    assert "Clear Cached Trails" in html
    assert "Clear cached Explore trails only?" in js
    assert "Clear cached map tiles only?" in js
    assert "cached Explore trails and cached map tiles" not in js
