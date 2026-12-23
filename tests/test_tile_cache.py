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
    assert compute_ttl(topo, httpx.Headers({}), now) == 14 * 86400
    assert compute_ttl(TILE_SOURCES["terrarium"], httpx.Headers({}), now) == 90 * 86400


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
        status, body, _, state = run(cache.get_tile("opentopo", 5, 1, 2, **kw))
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
    run(cache.get_tile("osm", 10, 100, 200, **kw))
    _expire(cache)
    down, calls = make_transport(lambda req, n: (_ for _ in ()).throw(
        httpx.ConnectError("offline", request=req)))
    status, body, _, state = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10_000_000, transport=down))
    assert (status, body, state) == (200, PNG, "stale")
    assert calls[0].headers.get("if-none-match") == '"abc"'  # conditional revalidation
    gone, _ = make_transport(lambda req, n: httpx.Response(404))
    status, _, _, _ = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10_000_000, transport=gone))
    assert status == 404
    assert cache.stats()["tiles"] == 0  # upstream deletion respected


def test_revalidation_304_refreshes(tmp_path):
    cache = TileCache(tmp_path)
    transport, _ = make_transport(ok_tile({"etag": '"abc"'}))
    kw = dict(enabled=True, cap_bytes=10_000_000, transport=transport)
    run(cache.get_tile("osm", 10, 100, 200, **kw))
    _expire(cache)
    not_mod, _ = make_transport(lambda req, n: httpx.Response(
        304, headers={"cache-control": "max-age=86400"}))
    status, body, _, state = run(cache.get_tile(
        "osm", 10, 100, 200, enabled=True, cap_bytes=10_000_000, transport=not_mod))
    assert (status, body, state) == (200, PNG, "revalidated")
    # Fresh again: next call is a hit with no upstream.
    boom, calls = make_transport(lambda req, n: httpx.Response(500))
    _, _, _, state = run(cache.get_tile(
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
    status, _, _, state = run(cache.get_tile("osm", 1, 1, 0, transport=huge, **kw))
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
