"""Regression tests for the Explore + gzip performance batch (2026-12-23).

Explore "checking cached tiles" rebuilt up to 600 discovered + unbounded
library trails at full geometry per pan, then gzip-9 compressed it.
Fixes: tiles-only plan, parallel decimated/capped cached bundle with
totals disclosed, center-distance ordering, fingerprint response cache,
scoped already-downloaded check, and gzip as a settings opt-in
(off by default, level 1, images/PBFs/streams excluded when on).
All offline; tmp dirs and monkeypatches only. No timing asserts.
"""

from __future__ import annotations

import gzip
import hashlib
import json
import math

import pytest
from fastapi.testclient import TestClient

TOKEN = "test-token-0123456789abcdef0123456789abcdef"
AUTH = {"Authorization": f"Bearer {TOKEN}"}
BBOX = (33.3, 33.6, -112.2, -111.9)  # south, north, west, east


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app import database, explore

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    database.init_db()
    explore._EXPLORE_BUNDLE_CACHE.clear()
    return database


def _coords(clat, clon, npts, span=0.05):
    return [
        [round(clon + 0.01 * math.sin(j / 7), 6), round(clat + span * j / max(1, npts - 1), 6)]
        for j in range(npts)
    ]


def _discovered(db, i, name, clat, clon, npts=260):
    return dict(
        cache_key=f"src::{i}", source="src", source_id=str(i), source_label="Src",
        name=name, country="USA", state="AZ", region="", distance_km=5.0,
        route_type="Loop", difficulty="", surface="", activities='["Hiking"]',
        description="", url="", min_lat=clat, max_lat=clat + 0.05,
        min_lon=clon - 0.01, max_lon=clon + 0.01, start_lat=clat, start_lon=clon,
        geojson=json.dumps({"type": "LineString", "coordinates": _coords(clat, clon, npts)}),
    )


def _library(db, i, name, clat, clon, npts=350, source="lib", source_id=None):
    return db.insert_trail(dict(
        name=name, filename=f"lib{i}.gpx", file_path=f"/tmp/lib{i}.gpx",
        country="USA", state="AZ", source=source, source_id=source_id or f"lib{i}",
        source_url="", sha256=hashlib.sha256(f"lib{i}-{name}".encode()).hexdigest(),
        distance_km=5.0, elevation_gain_m=100.0, elevation_loss_m=90.0,
        route_type="Loop", gpx_date="2026-01-01", min_lat=clat, max_lat=clat + 0.05,
        min_lon=clon - 0.01, max_lon=clon + 0.01, center_lat=clat + 0.025,
        center_lon=clon, start_lat=clat, start_lon=clon, end_lat=clat + 0.05,
        end_lon=clon, point_count=npts,
        geojson=json.dumps({"type": "LineString", "coordinates": _coords(clat, clon, npts)}),
    ))


def _seed_dense(db, n_disc=350, n_lib=10):
    recs = []
    for i in range(n_disc):
        clat = 33.32 + 0.2 * ((i * 37) % 100) / 100
        clon = -112.15 + 0.2 * ((i * 53) % 100) / 100
        recs.append(_discovered(db, i, f"{chr(65 + i % 26)} Trail {i}", clat, clon))
    db.upsert_discovered_trails(recs)
    for i in range(n_lib):
        _library(db, i, f"Lib {i}", 33.35 + 0.01 * i, -112.1 + 0.01 * i)


# ------------------------------------------------------------ plan split --

def test_plan_is_tiles_only_no_geometry(db):
    from app.explore import plan_explore_tiles

    _seed_dense(db, n_disc=5, n_lib=2)
    plan = plan_explore_tiles(*BBOX)
    assert "cached_geojson" not in plan
    assert plan["total_tiles"] == len(plan["tiles"]) > 0
    assert plan["cached_tiles"] + plan["missing_tiles"] == plan["total_tiles"]
    assert all("geometry" not in t for t in plan["tiles"])
    # Tiles ordered center-outward.
    assert plan["tiles"][0]["tile_key"]


def test_cached_bundle_caps_totals_and_decimates(db):
    from app.explore import EXPLORE_DISCOVERED_CAP, get_cached_explore_bbox

    _seed_dense(db, n_disc=350, n_lib=10)
    bundle = get_cached_explore_bbox(*BBOX, zoom=11)
    assert bundle["discovered_total"] == 350
    assert bundle["discovered_shown"] == EXPLORE_DISCOVERED_CAP == 300
    assert bundle["library_total"] == 10
    assert bundle["library_shown"] == 10
    assert bundle["count"] == 310
    assert bundle["total"] == 360
    assert bundle["truncated"] is True
    feats = bundle["geojson"]["features"]
    assert len(feats) == 310
    # Decimated well below the stored 260/350 points at zoom 11.
    for f in feats:
        assert len(f["geometry"]["coordinates"]) < 80
    # Full detail returns at street zoom.
    full = get_cached_explore_bbox(*BBOX, zoom=15)
    disc = [f for f in full["geojson"]["features"]
            if f["properties"]["source"] == "src"]
    assert disc and len(disc[0]["geometry"]["coordinates"]) == 260


def test_center_ordering_beats_alphabetical_truncation(db):
    from app.explore import get_cached_explore_bbox

    # 350 "A…" trails far from center + one "Z…" trail at dead center.
    recs = [
        _discovered(db, i, f"A Trail {i}", 33.31, -112.19, npts=10)
        for i in range(350)
    ]
    recs.append(_discovered(db, 9999, "Z Center Trail", 33.45, -112.05, npts=10))
    db.upsert_discovered_trails(recs)
    bundle = get_cached_explore_bbox(*BBOX, zoom=11)
    names = [f["properties"]["name"] for f in bundle["geojson"]["features"]]
    assert "Z Center Trail" in names
    assert bundle["discovered_total"] == 351
    assert bundle["truncated"] is True


def test_already_downloaded_scoped_check(db):
    from app.explore import get_cached_explore_bbox

    db.upsert_discovered_trails([
        _discovered(db, 1, "Saved One", 33.45, -112.05, npts=10),
        _discovered(db, 2, "Unsaved One", 33.46, -112.06, npts=10),
    ])
    # Same source::source_id in library -> already_downloaded, and the
    # library overlay does not duplicate it.
    _library(db, 1, "Saved One", 33.45, -112.05, npts=10,
             source="src", source_id="1")
    bundle = get_cached_explore_bbox(*BBOX, zoom=11)
    by_name = {f["properties"]["name"]: f["properties"]
               for f in bundle["geojson"]["features"]}
    assert by_name["Saved One"]["already_downloaded"] is True
    assert by_name["Unsaved One"]["already_downloaded"] is False
    assert bundle["count"] == 2
    assert bundle["total"] == 2
    assert bundle["truncated"] is False


def test_response_cache_hit_and_fingerprint_invalidation(db):
    from app.explore import get_cached_explore_bbox

    _seed_dense(db, n_disc=5, n_lib=1)
    first = get_cached_explore_bbox(*BBOX, zoom=11)
    assert first["response_cache"] is False
    second = get_cached_explore_bbox(*BBOX, zoom=11)
    assert second["response_cache"] is True
    assert second["count"] == first["count"]
    # Different zoom bucket is a different entry.
    assert get_cached_explore_bbox(*BBOX, zoom=12)["response_cache"] is False
    # Ingest (library insert) changes the fingerprint -> rebuild.
    _library(db, 99, "New Lib", 33.45, -112.05, npts=10)
    third = get_cached_explore_bbox(*BBOX, zoom=11)
    assert third["response_cache"] is False
    assert third["library_total"] == first["library_total"] + 1
    # Discovered upsert also invalidates.
    db.upsert_discovered_trails([_discovered(db, 777, "New Disc", 33.45, -112.05, npts=10)])
    fourth = get_cached_explore_bbox(*BBOX, zoom=11)
    assert fourth["response_cache"] is False
    assert fourth["discovered_total"] == first["discovered_total"] + 1
    # Clear-cache invalidates too.
    db.clear_discovered_cache()
    fifth = get_cached_explore_bbox(*BBOX, zoom=11)
    assert fifth["response_cache"] is False
    assert fifth["discovered_total"] == 0


def test_scoped_source_keys_and_counts(db):
    _seed_dense(db, n_disc=3, n_lib=2)
    assert db.count_discovered_in_bbox(*BBOX) == 3
    assert db.count_trails_in_bbox(*BBOX) == 2
    assert db.get_existing_source_keys_for(["lib::lib0", "src::0", "nope"]) == {"lib::lib0"}
    assert db.get_existing_source_keys_for([]) == set()


# ------------------------------------------------------------------ gzip --

@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app import main

    main._set_gzip_enabled(False)
    yield TestClient(main.app, base_url="http://127.0.0.1:8765",
                     raise_server_exceptions=False)
    main._set_gzip_enabled(False)


def test_gzip_off_by_default(client):
    from app.config import AppSettings

    assert AppSettings().gzip_enabled is False
    res = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers.get("content-encoding") is None


def test_gzip_on_compresses_text_and_pbf(client):
    from app import main

    main._set_gzip_enabled(True)
    res = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
    assert res.status_code == 200
    assert res.headers.get("content-encoding") == "gzip"
    # TestClient/httpx transparently decodes; body must be intact JS.
    assert len(res.content) > 100_000
    # Glyph PBF protobuf compresses ~39% and the browser decompresses
    # transparently for MapLibre, so it IS gzipped (perceived-perf #15).
    pbf = client.get(
        "/static/vendor/fonts/Noto Sans Regular/0-255.pbf",
        headers={"Accept-Encoding": "gzip"},
    )
    assert pbf.status_code == 200
    assert pbf.headers.get("content-encoding") == "gzip"
    assert len(pbf.content) > 10_000  # decoded body intact


def test_gzip_middleware_exclusions_and_level():
    import asyncio

    from app.http_gzip import ConditionalGZipMiddleware

    async def run(content_type, body, enabled=True):
        sent = []

        async def app(scope, receive, send):
            await send({"type": "http.response.start", "status": 200,
                        "headers": [(b"content-type", content_type.encode()),
                                    (b"content-length", str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})

        mw = ConditionalGZipMiddleware(app, enabled_getter=lambda: enabled,
                                       minimum_size=1024, compresslevel=1)
        scope = {"type": "http",
                 "headers": [(b"accept-encoding", b"gzip")]}
        await mw(scope, None, lambda m: _collect(sent, m))
        return sent

    async def _collect(sent, m):
        sent.append(m)

    big = b"x" * 5000
    # JSON compresses at level 1 and round-trips.
    sent = asyncio.run(run("application/json", big))
    headers = dict(sent[0]["headers"])
    assert headers[b"content-encoding"] == b"gzip"
    assert gzip.decompress(sent[1]["body"]) == big
    # PNG tile / NDJSON stream pass through untouched.
    for ctype in ("image/png", "application/x-ndjson", "application/octet-stream"):
        sent = asyncio.run(run(ctype, big))
        assert b"content-encoding" not in dict(sent[0]["headers"])
        assert sent[1]["body"] == big
    # Disabled: straight pass-through even for JSON.
    sent = asyncio.run(run("application/json", big, enabled=False))
    assert sent[1]["body"] == big
    # Small body under minimum_size is not compressed.
    sent = asyncio.run(run("application/json", b"{}"))
    assert b"content-encoding" not in dict(sent[0]["headers"])


def test_gzip_setting_roundtrip_and_secrets_unaffected(client, monkeypatch):
    from app import main
    from app.config import AppSettings

    store = {"settings": AppSettings(brave_api_key="BRAVE-SECRET")}
    monkeypatch.setattr(main, "load_settings",
                        lambda: store["settings"].model_copy(deep=True))

    def _save(s):
        store["settings"] = s.model_copy(deep=True)
        return s

    monkeypatch.setattr(main, "save_settings", _save)
    monkeypatch.setattr(main.downloads_watcher, "get_status", lambda: {"running": False})
    monkeypatch.setattr(main.downloads_watcher, "sync_with_settings", lambda s: None)

    res = client.get("/api/settings", headers=AUTH)
    assert res.json()["settings"]["gzip_enabled"] is False
    assert res.json()["settings"]["brave_api_key_set"] is True
    assert "BRAVE-SECRET" not in res.text

    # UI sends the masked sentinel for saved secrets ("keep stored value").
    from app.security import MASKED_SECRET

    res = client.put("/api/settings", headers=AUTH,
                     json={"gzip_enabled": True, "brave_api_key": MASKED_SECRET})
    assert res.status_code == 200
    assert res.json()["settings"]["gzip_enabled"] is True
    assert "BRAVE-SECRET" not in res.text
    assert store["settings"].brave_api_key == "BRAVE-SECRET"
    # In-memory flag flipped without a file re-read per request.
    assert main._gzip_is_enabled() is True
    res = client.get("/static/app.js", headers={"Accept-Encoding": "gzip"})
    assert res.headers.get("content-encoding") == "gzip"

    res = client.put("/api/settings", headers=AUTH,
                     json={"gzip_enabled": False, "brave_api_key": MASKED_SECRET})
    assert res.json()["settings"]["gzip_enabled"] is False
    assert main._gzip_is_enabled() is False
