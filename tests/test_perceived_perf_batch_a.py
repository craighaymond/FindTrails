"""Batch A perceived-perf: refresh coalescing, slim geojson/list
payloads, lazy geocoder + health-poll browser open, parallel waterfall
with ETag/304. Offline; tmp dirs and monkeypatches only."""
from __future__ import annotations

import hashlib
import json
import math
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest
from fastapi.testclient import TestClient

ROOT = Path(__file__).parent.parent
APP_JS = ROOT / "app" / "static" / "app.js"
TOKEN = "batch-a-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def db(tmp_path, monkeypatch):
    from app import database

    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    database.init_db()
    return database


def _insert(db, name, source="test", clat=33.45, clon=-112.07, npts=50):
    coords = [[round(clon + 0.001 * math.sin(j / 5), 6), round(clat + j * 0.0004, 6)]
              for j in range(npts)]
    return db.insert_trail({
        "name": name, "filename": f"{name}.gpx", "file_path": f"/tmp/{name}.gpx",
        "country": "USA", "state": "AZ", "source": source, "source_id": name,
        "source_url": "https://example.org/x",
        "sha256": hashlib.sha256(name.encode()).hexdigest(),
        "distance_km": 5.0, "elevation_gain_m": 100.0, "elevation_loss_m": 90.0,
        "route_type": "Loop", "difficulty": "blue", "activities": ["hiking"],
        "gpx_date": "2026-01-01",
        "min_lat": clat, "max_lat": clat + (npts - 1) * 0.0004,
        "min_lon": clon - 0.001, "max_lon": clon + 0.001,
        "center_lat": clat + 0.01, "center_lon": clon,
        "start_lat": clat, "start_lon": clon,
        "end_lat": clat + (npts - 1) * 0.0004, "end_lon": clon,
        "point_count": npts,
        "geojson": json.dumps({"type": "LineString", "coordinates": coords}),
    })


def _req(etag=None):
    return SimpleNamespace(headers={"if-none-match": etag} if etag else {})


# ------------------------------------------------------------- #4 lazy geo --

def test_import_main_does_not_load_geocoder_stack():
    code = (
        "import sys; import app.main; "
        "print([m for m in ('reverse_geocoder', 'pycountry', 'scipy', 'numpy') "
        "if m in sys.modules])"
    )
    out = subprocess.run(
        [sys.executable, "-c", code], cwd=ROOT,
        capture_output=True, text=True, timeout=120,
    )
    assert out.returncode == 0, out.stderr
    assert out.stdout.strip() == "[]"


def test_geocoder_lazy_paths_still_work():
    from app.geocoder import (
        reverse_geocode_batch,
        reverse_geocode_offline,
        sanitize_fs_name,
    )

    assert sanitize_fs_name("CON.gpx") == "CON_.gpx"
    assert reverse_geocode_batch([]) == []
    country, state = reverse_geocode_offline(33.46, -111.48)
    assert (country, state) == ("United States", "Arizona")
    assert reverse_geocode_batch([(33.46, -111.48)])[0] == ("United States", "Arizona")


def test_browser_open_polls_health_then_opens(monkeypatch):
    import run

    answers = iter([False, False, True])
    opened = []
    monkeypatch.setattr(run, "_is_our_server", lambda url: next(answers))
    monkeypatch.setattr(run.webbrowser, "open", opened.append)
    monkeypatch.setattr(run.time, "sleep", lambda _s: None)
    run._open_browser_when_ready("http://127.0.0.1:8765", "http://127.0.0.1:8765/#t")
    assert opened == ["http://127.0.0.1:8765/#t"]


def test_browser_open_timeout_still_opens(monkeypatch):
    import run

    opened = []
    monkeypatch.setattr(run, "_is_our_server", lambda url: False)
    monkeypatch.setattr(run.webbrowser, "open", opened.append)
    run._open_browser_when_ready(
        "http://127.0.0.1:8765", "http://127.0.0.1:8765/#t", timeout=0.05
    )
    assert opened == ["http://127.0.0.1:8765/#t"]
    assert "time.sleep(1.2)" not in (ROOT / "run.py").read_text(encoding="utf-8")


# ------------------------------------------- fingerprint exactness (ETag) --

def test_fingerprint_tracks_notes_and_same_length_rename(db):
    trail = _insert(db, "alpha")
    fp1 = db.get_library_fingerprint()
    db.update_trail_meta(trail["id"], notes="bring water")
    fp2 = db.get_library_fingerprint()
    assert fp1 != fp2  # notes are invisible to the old aggregate fingerprint
    with db.get_db() as conn:  # same-length rename, direct SQL
        conn.execute("UPDATE trails SET name = 'alphe' WHERE id = ?", (trail["id"],))
    assert db.get_library_fingerprint() != fp2
    assert db.get_library_summary()["library_fingerprint"].startswith(
        db.get_library_fingerprint().split(":")[0] + ":"
    )


# ------------------------------------------------- #2/#8 slim + ETag/304 --

def test_list_slim_fields_etag_304_and_invalidation(db):
    from app import main

    _insert(db, "alpha")
    main._LIST_RESPONSE_CACHE.clear()
    resp = main.api_list_trails(request=_req(), q=None, country=None, state=None, source=None)
    assert resp.status_code == 200
    etag = resp.headers["etag"]
    trail = json.loads(resp.body)["trails"][0]
    for dropped in ("filename", "file_path", "source_id", "source_url", "sha256",
                    "end_lat", "end_lon", "center_lat", "center_lon",
                    "point_count", "created_at"):
        assert dropped not in trail
    for kept in ("id", "name", "country", "state", "source", "distance_km",
                 "elevation_gain_m", "route_type", "difficulty", "activities",
                 "gpx_date", "user_rating", "notes", "min_lat", "max_lat",
                 "min_lon", "max_lon", "start_lat", "start_lon"):
        assert kept in trail
    # Internal callers still get the full record.
    assert db.list_trails()[0]["file_path"] == "/tmp/alpha.gpx"

    resp304 = main.api_list_trails(
        request=_req(etag), q=None, country=None, state=None, source=None)
    assert resp304.status_code == 304 and resp304.body == b""

    db.update_trail_meta(trail["id"], notes="changed")
    resp2 = main.api_list_trails(
        request=_req(etag), q=None, country=None, state=None, source=None)
    assert resp2.status_code == 200
    assert resp2.headers["etag"] != etag
    assert json.loads(resp2.body)["trails"][0]["notes"] == "changed"


def test_geojson_slim_props_etag_304_and_rename_invalidation(db):
    from app import main

    _insert(db, "alpha")
    _insert(db, "watch", source="device:garmin", clat=34.45)
    main._GEOJSON_RESPONSE_CACHE.clear()
    kw = dict(q=None, country=None, state=None, source=None,
              south=None, north=None, west=None, east=None, zoom=8)
    resp = main.api_trails_geojson(request=_req(), **kw)
    assert resp.status_code == 200
    etag = resp.headers["etag"]
    data = json.loads(resp.body)
    points = {f["properties"]["id"]: f["properties"]
              for f in data["points"]["features"]}
    lines = {f["properties"]["name"]: f["properties"]
             for f in data["lines"]["features"]}
    assert sorted(points.values(), key=lambda p: p["id"])[0].keys() == {"id"}
    assert {"id", "device"} in [set(p) for p in points.values()]
    assert set(lines["alpha"]) == {"id", "name"}
    assert set(lines["watch"]) == {"id", "name", "device"}
    assert lines["watch"]["device"] == 1

    resp304 = main.api_trails_geojson(request=_req(etag), **kw)
    assert resp304.status_code == 304 and resp304.body == b""

    with db.get_db() as conn:
        conn.execute("UPDATE trails SET name = 'alphe' WHERE name = 'alpha'")
    resp2 = main.api_trails_geojson(request=_req(etag), **kw)
    assert resp2.status_code == 200
    names = [f["properties"]["name"]
             for f in json.loads(resp2.body)["lines"]["features"]]
    assert "alphe" in names and "alpha" not in names


def test_etag_round_trip_through_http(db, monkeypatch):
    from app import main

    _insert(db, "alpha")
    main._LIST_RESPONSE_CACHE.clear()
    main._GEOJSON_RESPONSE_CACHE.clear()
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    client = TestClient(main.app, base_url="http://127.0.0.1:8765")
    for path in ("/api/trails", "/api/trails/geojson?zoom=8"):
        first = client.get(path, headers=AUTH)
        assert first.status_code == 200, first.text
        etag = first.headers["etag"]
        second = client.get(path, headers={**AUTH, "If-None-Match": etag})
        assert second.status_code == 304 and second.content == b""


# ------------------------------------------------------ settings disk cache --

def test_settings_cache_copy_isolation_and_external_edit(tmp_path, monkeypatch):
    from app import config

    settings_file = tmp_path / "settings.json"
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "SETTINGS_FILE", settings_file)
    settings_file.write_text(json.dumps({"trails_dir": str(tmp_path / "a")}))
    loaded = config.load_settings()
    loaded.trails_dir = str(tmp_path / "mutated")
    # Mutating a returned object must not poison the cache.
    assert config.load_settings().trails_dir == str(tmp_path / "a")
    # External edit (new mtime) reloads.
    settings_file.write_text(json.dumps({"trails_dir": str(tmp_path / "b")}))
    st = settings_file.stat()
    os.utime(settings_file, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    assert config.load_settings().trails_dir == str(tmp_path / "b")
    # save_settings refreshes the cache.
    config.save_settings(config.AppSettings(trails_dir=str(tmp_path / "c")))
    assert config.load_settings().trails_dir == str(tmp_path / "c")


# ------------------------------------------- #1/#8 frontend source checks --

def test_frontend_coalesce_parallel_etag_and_slim_prop_consumers():
    js = APP_JS.read_text(encoding="utf-8")
    # Coalescing is opt-in at duplicate-prone sites; post-mutation
    # callers keep the fresh-fetch default.
    assert "refreshLibrary({ coalesce: true })" in js  # boot + map load
    assert "let _refreshSeq = 0" in js
    assert "seq === _refreshSeq" in js  # latest-wins guard
    assert "_refreshInFlight.key === key" in js
    # Parallel waterfall: summary+list together, geo speculative.
    assert "await Promise.all([" in js
    assert '_libraryGeoNeedsFetch(_libraryGeoCache?.fingerprint)' in js
    # ETag conditional client on the two big payloads.
    assert "etagCache: true" in js
    assert '"If-None-Match": cachedEntry.etag' in js
    assert "res.status === 304 && cachedEntry" in js
    # Slim geo props: device paint flag, popup/hover resolve from list.
    assert '["==", ["get", "device"], 1]' in js
    assert '["get", "source"]' not in js
    assert "_libraryTrailById(f.properties?.id)" in js
    assert "_libraryTrailById(featureProps?.id)" in js
    assert "onclick=" not in js
