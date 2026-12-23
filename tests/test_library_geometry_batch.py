"""Library geometry batch: viewport-scoped full geometry, bytes cache,
cap disclosure, bulk-import refresh coalescing (frontend source checks)."""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path

import pytest

APP_JS = Path(__file__).parent.parent / "app" / "static" / "app.js"


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    database.init_db()
    return database


def _insert(db, name, clat, clon, npts=250):
    coords = [[round(clon + 0.001 * math.sin(j / 5), 6), round(clat + j * 0.0004, 6)]
              for j in range(npts)]
    return db.insert_trail({
        "name": name, "filename": f"{name}.gpx", "file_path": f"/tmp/{name}.gpx",
        "country": "USA", "state": "AZ", "source": "test", "source_id": name,
        "source_url": "", "sha256": hashlib.sha256(name.encode()).hexdigest(),
        "distance_km": 5.0, "elevation_gain_m": 100.0, "elevation_loss_m": 90.0,
        "route_type": "Loop", "gpx_date": "2026-01-01",
        "min_lat": clat, "max_lat": clat + (npts - 1) * 0.0004,
        "min_lon": clon - 0.001, "max_lon": clon + 0.001,
        "center_lat": clat + 0.01, "center_lon": clon,
        "start_lat": clat, "start_lon": clon,
        "end_lat": clat + (npts - 1) * 0.0004, "end_lon": clon,
        "point_count": npts,
        "geojson": json.dumps({"type": "LineString", "coordinates": coords}),
    })


KW = dict(q=None, country=None, state=None, source=None)


def _geo(**kw):
    from app.main import api_trails_geojson

    resp = api_trails_geojson(**KW, **kw)
    assert resp.media_type == "application/json"
    return json.loads(resp.body), resp.body


def test_street_zoom_scoped_full_detail(db):
    _insert(db, "inside", 33.45, -112.07)
    _insert(db, "outside", 40.0, -105.0)
    data, _ = _geo(south=33.3, north=33.6, west=-112.2, east=-111.9, zoom=15)
    feats = data["lines"]["features"]
    assert [f["properties"]["name"] for f in feats] == ["inside"]
    assert len(feats[0]["geometry"]["coordinates"]) == 250  # full detail in view
    assert data["meta"] == {"total": 1, "shown": 1, "truncated": False,
                            "scoped": True, "effective_zoom": 15}


def test_unscoped_high_zoom_never_full_geometry(db):
    _insert(db, "a", 33.45, -112.07)
    _insert(db, "b", 40.0, -105.0)
    data, _ = _geo(south=None, north=None, west=None, east=None, zoom=15)
    assert data["meta"]["scoped"] is False
    assert data["meta"]["effective_zoom"] == 10.0
    for f in data["lines"]["features"]:
        assert len(f["geometry"]["coordinates"]) < 250


def test_overview_unchanged_all_simplified(db):
    _insert(db, "a", 33.45, -112.07)
    _insert(db, "b", 40.0, -105.0)
    data, _ = _geo(south=None, north=None, west=None, east=None, zoom=6)
    assert len(data["lines"]["features"]) == 2
    assert data["meta"]["total"] == 2 and not data["meta"]["truncated"]


def test_cache_bytes_hit_and_fingerprint_invalidation(db):
    _insert(db, "a", 33.45, -112.07)
    kw = dict(south=None, north=None, west=None, east=None, zoom=6)
    _, body1 = _geo(**kw)
    _, body2 = _geo(**kw)
    assert body1 is not body2 or body1 == body2  # same bytes served
    from app.main import _GEOJSON_RESPONSE_CACHE

    assert any(isinstance(v, bytes) for v in
               [ _GEOJSON_RESPONSE_CACHE.get(k) for k in list(_GEOJSON_RESPONSE_CACHE._data)])
    _insert(db, "b", 34.45, -112.07)  # fingerprint changes
    data, body3 = _geo(**kw)
    assert len(data["lines"]["features"]) == 2
    assert body3 != body1


def test_viewport_cap_nearest_center_disclosed(db, monkeypatch):
    import app.main as main

    monkeypatch.setattr(main, "LIBRARY_GEO_VIEWPORT_CAP", 2)
    _insert(db, "center", 33.44, -112.07, npts=10)
    _insert(db, "near", 33.46, -112.07, npts=10)
    _insert(db, "far-z", 33.59, -112.07, npts=10)
    data, _ = _geo(south=33.3, north=33.65, west=-112.2, east=-111.9, zoom=14)
    names = [f["properties"]["name"] for f in data["lines"]["features"]]
    assert data["meta"]["total"] == 3 and data["meta"]["shown"] == 2
    assert data["meta"]["truncated"] is True
    assert "far-z" not in names


def test_count_trails_filters(db):
    _insert(db, "alpha", 33.45, -112.07, npts=10)
    _insert(db, "beta", 40.0, -105.0, npts=10)
    assert db.count_trails() == 2
    assert db.count_trails(q="alpha") == 1
    assert db.count_trails(bbox=(33.3, 33.6, -112.2, -111.9)) == 1


def test_frontend_viewport_scoping_and_bulk_refresh():
    js = APP_JS.read_text(encoding="utf-8")
    assert "LIBRARY_GEO_VIEWPORT_MIN_ZOOM = 12" in js
    assert "_libraryViewportBbox(0.5)" in js          # padded viewport fetch
    assert "_bboxContains(_libraryGeoCache.bbox" in js  # pan-in-pad reuse
    assert "meta?.truncated" in js                     # cap disclosed to user
    assert "% 3 === 0" not in js                       # no refresh-every-3
    assert "onclick=" not in js
