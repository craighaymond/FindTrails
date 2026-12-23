"""Regression tests for the performance fix batch (2026-12-23 review).

Covers: bbox SQL filtering, geojson bbox/zoom simplification, bounded
caches + discovered-cache pruning, cluster bbox gating, scan/enrich
change-detection, recorded-paces caching/invalidation, gzip/static
cache headers, and heartbeat responsiveness during a heavy ingest.
All offline; tmp dirs and monkeypatches only. No timing asserts.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

TOKEN = "perf-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    database.init_db()
    return database


def _insert_trail(db, name, clat, clon, npts=50, source="test"):
    coords = [
        [round(clon + 0.001 * math.sin(j / 5), 6), round(clat + j * 0.0004, 6)]
        for j in range(npts)
    ]
    record = {
        "name": name,
        "filename": f"{name}.gpx",
        "file_path": f"/tmp/{name}.gpx",
        "country": "USA",
        "state": "AZ",
        "source": source,
        "source_id": name,
        "source_url": "",
        "sha256": hashlib.sha256(name.encode()).hexdigest(),
        "distance_km": 5.0,
        "elevation_gain_m": 100.0,
        "elevation_loss_m": 90.0,
        "route_type": "Loop",
        "gpx_date": "2026-01-01",
        "min_lat": clat,
        "max_lat": clat + (npts - 1) * 0.0004,
        "min_lon": clon - 0.001,
        "max_lon": clon + 0.001,
        "center_lat": clat + 0.01,
        "center_lon": clon,
        "start_lat": clat,
        "start_lon": clon,
        "end_lat": clat + (npts - 1) * 0.0004,
        "end_lon": clon,
        "point_count": npts,
        "geojson": json.dumps({"type": "LineString", "coordinates": coords}),
    }
    return db.insert_trail(record)


# ------------------------------------------------------------- bbox SQL ----

def test_list_trails_bbox_inside_outside_edge(db):
    _insert_trail(db, "inside", 33.45, -112.07)
    _insert_trail(db, "outside", 40.0, -105.0)
    _insert_trail(db, "edge", 33.59, -112.07)  # overlaps north edge 33.6
    names = {t["name"] for t in db.list_trails_in_bbox(33.3, 33.6, -112.2, -111.9)}
    assert names == {"inside", "edge"}
    assert db.list_trails_in_bbox(0, 1, 0, 1) == []


def test_list_trails_bbox_antimeridian(db):
    _insert_trail(db, "fiji-side", -17.7, 178.0)
    _insert_trail(db, "samoa-side", -13.8, -172.0)
    _insert_trail(db, "elsewhere", 33.45, -112.07)
    # west > east wraps across 180/-180
    names = {t["name"] for t in db.list_trails_in_bbox(-20, -10, 170, -165)}
    assert names == {"fiji-side", "samoa-side"}


def test_list_trails_explicit_columns_no_geojson_drag(db):
    _insert_trail(db, "inside", 33.45, -112.07)
    rows = db.list_trails(include_geojson=False)
    assert rows and "geojson" not in rows[0]
    assert rows[0]["name"] == "inside" and rows[0]["sha256"]
    rows_gj = db.list_trails(include_geojson=True)
    assert rows_gj[0]["geojson"]["type"] == "LineString"


def test_cluster_points_bbox_gated(db):
    _insert_trail(db, "inside", 33.45, -112.07)
    _insert_trail(db, "outside", 40.0, -105.0)
    pts = db.list_cluster_points(bbox=(33.3, 33.6, -112.2, -111.9))
    assert [p["name"] for p in pts] == ["inside"]
    assert len(db.list_cluster_points()) == 2
    assert len(db.list_cluster_points(limit=1)) == 1


# ---------------------------------------------------------- geojson API ----

def test_geojson_bbox_and_zoom_simplification(db):
    from app.main import api_trails_geojson

    _insert_trail(db, "inside", 33.45, -112.07, npts=250)
    _insert_trail(db, "outside", 40.0, -105.0, npts=250)
    kw = dict(q=None, country=None, state=None, source=None)

    def geo(**gkw):
        return json.loads(api_trails_geojson(**kw, **gkw).body)

    scoped = geo(south=33.3, north=33.6, west=-112.2, east=-111.9, zoom=10)
    assert [f["properties"]["name"] for f in scoped["lines"]["features"]] == ["inside"]

    overview = geo(south=None, north=None, west=None, east=None, zoom=6)
    assert len(overview["lines"]["features"]) == 2
    for f in overview["lines"]["features"]:
        coords = f["geometry"]["coordinates"]
        assert 2 <= len(coords) < 250  # simplified, endpoints kept
    # Full geometry is viewport-scoped only (library-geometry batch):
    full = geo(south=33.3, north=33.6, west=-112.2, east=-111.9, zoom=15)
    assert len(full["lines"]["features"][0]["geometry"]["coordinates"]) == 250
    unscoped = geo(south=None, north=None, west=None, east=None, zoom=15)
    for f in unscoped["lines"]["features"]:
        assert len(f["geometry"]["coordinates"]) < 250


def test_simplify_line_endpoints_and_tolerance():
    from app.geometry import simplify_line, tolerance_for_zoom

    coords = [[i * 0.001, 0.0001 * ((i % 2) * 2 - 1)] for i in range(100)]
    out = simplify_line(coords, tolerance_for_zoom(8))
    assert out[0] == coords[0] and out[-1] == coords[-1]
    assert len(out) < len(coords)
    assert simplify_line(coords, 0) == coords
    assert tolerance_for_zoom(14) == 0.0
    assert tolerance_for_zoom(None) == 0.0


# --------------------------------------------------------------- caches ----

def test_bounded_cache_eviction_and_ttl():
    from app.bounded_cache import BoundedTTLCache

    cache = BoundedTTLCache(maxsize=3, ttl_seconds=None)
    for i in range(10):
        cache[i] = i * i
    assert len(cache) == 3
    assert cache.get(9) == 81
    assert cache.get(0) is None
    # LRU: touching 7 protects it from next eviction
    assert cache.get(7) == 49
    cache[100] = 1
    assert cache.get(7) == 49
    assert cache.get(8) is None

    ttl_cache = BoundedTTLCache(maxsize=10, ttl_seconds=0.05)
    ttl_cache["a"] = 1
    assert ttl_cache.get("a") == 1
    time.sleep(0.07)
    assert ttl_cache.get("a") is None


def test_adapter_caches_are_bounded():
    from app.bounded_cache import BoundedTTLCache
    from app.sources import SOURCES

    bounded = [a for a in SOURCES.values() if hasattr(a, "_cache")]
    assert bounded, "expected adapters with _cache"
    for adapter in bounded:
        assert isinstance(adapter._cache, BoundedTTLCache)
        assert adapter._cache.maxsize <= 500


def _discovered_record(i, cached_days_ago=0):
    return {
        "cache_key": f"test::{i}",
        "source": "test",
        "source_id": str(i),
        "source_label": "Test",
        "name": f"Discovered {i}",
        "country": "USA",
        "state": "AZ",
        "region": "",
        "distance_km": 1.0,
        "route_type": "Trail",
        "difficulty": "",
        "surface": "",
        "activities": "[]",
        "description": "",
        "url": "",
        "min_lat": 33.4,
        "max_lat": 33.5,
        "min_lon": -112.1,
        "max_lon": -112.0,
        "start_lat": 33.45,
        "start_lon": -112.07,
        "geojson": json.dumps({"type": "LineString", "coordinates": [[-112.07, 33.45], [-112.06, 33.46]]}),
    }


def test_discovered_cache_prune_cap_and_ttl(db):
    from datetime import datetime, timedelta, timezone

    db.upsert_discovered_trails([_discovered_record(i) for i in range(10)])
    assert db.get_cache_stats()["total_cached"] == 10
    removed = db.prune_discovered_cache(max_rows=4, ttl_days=90)
    assert removed == 6
    assert db.get_cache_stats()["total_cached"] == 4

    # Age the survivors past TTL; prune removes them.
    old = (datetime.now(timezone.utc) - timedelta(days=120)).isoformat()
    with db.get_db() as conn:
        conn.execute("UPDATE discovered_cache SET cached_at = ?", (old,))
    removed = db.prune_discovered_cache(max_rows=100, ttl_days=90)
    assert removed == 4
    assert db.get_cache_stats()["total_cached"] == 0


# ---------------------------------------------- scan / enrich / paces -----

def _write_gpx(path: Path, name: str, lat0: float = 33.4, npts: int = 60, timed: bool = False):
    pts = []
    for j in range(npts):
        t = ""
        if timed:
            secs = j * (5 + (j % 7))  # varying pace, not synthetic-constant
            t = f"<time>2026-01-01T{10 + secs // 3600:02d}:{(secs // 60) % 60:02d}:{secs % 60:02d}Z</time>"
        pts.append(
            f'<trkpt lat="{lat0 + j * 0.0005:.6f}" lon="{-112.0 + 0.0003 * math.sin(j / 8):.6f}">'
            f"<ele>{300 + j * 2:.1f}</ele>{t}</trkpt>"
        )
    path.write_text(
        '<?xml version="1.0"?><gpx version="1.1" creator="test" '
        'xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>{name}</name><trkseg>{''.join(pts)}</trkseg></trk></gpx>"
    )


def test_scan_skips_unchanged_and_picks_up_new(db, tmp_path):
    from app.config import AppSettings
    from app.organizer import enrich_library_trails, scan_library_folder

    trails_dir = tmp_path / "trails"
    trails_dir.mkdir()
    for i in range(3):
        _write_gpx(trails_dir / f"t{i}.gpx", f"Trail {i}", lat0=33.4 + i * 0.1)
    settings = AppSettings(trails_dir=str(trails_dir))

    first = scan_library_folder(settings)
    assert first["imported"] == 3
    second = scan_library_folder(settings)
    assert second == {"imported": 0, "duplicate_exact": 3, "duplicate_spatial": 0, "error": 0}

    _write_gpx(trails_dir / "t3.gpx", "Trail 3", lat0=33.8)
    third = scan_library_folder(settings)
    assert third["imported"] == 1 and third["duplicate_exact"] == 3

    # All have elevation + sha matches DB: enrich is a no-op skip.
    counts = enrich_library_trails()
    assert counts["enriched_elevation"] == 0
    assert counts["skipped"] == 4


def test_recorded_paces_cache_and_invalidation(tmp_path, monkeypatch):
    import app.gpx_utils as gu

    gu._PACE_EXTRACT_CACHE.clear()
    gpx_path = tmp_path / "paced.gpx"
    _write_gpx(gpx_path, "Paced", npts=200, timed=True)
    trail = {
        "file_path": str(gpx_path),
        "distance_km": 11.0,
        "elevation_gain_m": 400.0,
        "name": "Paced Hike",
        "source": "test",
        "notes": "",
        "source_id": "1",
    }
    parse_calls = {"n": 0}
    real_parse = gu.gpxpy.parse

    def counting_parse(text):
        parse_calls["n"] += 1
        return real_parse(text)

    monkeypatch.setattr(gu.gpxpy, "parse", counting_parse)
    first = gu.analyze_recorded_paces([trail])
    assert first["scanned_trails"] == 1
    assert parse_calls["n"] == 1
    second = gu.analyze_recorded_paces([trail])
    assert second == first
    assert parse_calls["n"] == 1  # served from extraction cache

    # File change (size + mtime) invalidates exactly that entry.
    _write_gpx(gpx_path, "Paced Longer", npts=260, timed=True)
    third = gu.analyze_recorded_paces([trail])
    assert parse_calls["n"] == 2
    assert third["scanned_trails"] == 1


# ------------------------------------------------- gzip / static / auth ---

@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def test_static_gzip_and_revalidate_headers(client):
    # Gzip is a settings opt-in, OFF by default (localhost bytes are free);
    # revalidation headers apply either way. Opt-in behavior is covered
    # in tests/test_explore_gzip_batch.py.
    from app import main

    main._set_gzip_enabled(False)
    res = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers.get("content-encoding") is None
    assert res.headers.get("cache-control") == "no-cache"
    assert res.headers.get("etag") or res.headers.get("last-modified")


def test_security_boundary_still_enforced(client):
    assert client.get("/api/trails").status_code == 401
    assert client.get("/api/trails/geojson").status_code == 401
    assert client.get("/api/health").status_code == 200


def test_heartbeat_responsive_during_heavy_ingest(client, monkeypatch):
    """Strava ingest (sync parse/DEM) must not block the event loop."""
    import httpx

    from app import main
    from app.organizer import IngestResult

    async def fake_download(kind, strava_id, name, settings):
        return b"<gpx/>", "fake.gpx"

    def slow_ingest(**kwargs):
        time.sleep(0.6)  # synchronous CPU/DEM stand-in
        return IngestResult(status="imported", message="ok", trail={"id": 1})

    monkeypatch.setattr("app.strava.download_strava_item_gpx", fake_download)
    monkeypatch.setattr(main, "ingest_gpx_bytes", slow_ingest)

    async def run():
        transport = httpx.ASGITransport(app=main.app)
        async with httpx.AsyncClient(
            transport=transport, base_url="http://127.0.0.1:8765"
        ) as ac:
            import_task = asyncio.create_task(
                ac.post(
                    "/api/strava/import",
                    headers=AUTH,
                    json={"items": [{"kind": "activity", "strava_id": "1", "name": "x"}]},
                )
            )
            await asyncio.sleep(0.05)
            start = time.perf_counter()
            health = await ac.get("/api/health")
            latency = time.perf_counter() - start
            result = await import_task
            return health, latency, result

    health, latency, result = asyncio.run(run())
    assert health.status_code == 200
    assert latency < 0.3, f"heartbeat blocked {latency:.2f}s during ingest"
    assert result.status_code == 200
    assert result.json()["results"][0]["status"] == "imported"
