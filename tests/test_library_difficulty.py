"""My Trails difficulty: columns, migration, backfill, save paths, UI.

Difficulty/activities used to live only on discovered_cache, so saving a
trail dropped them and My Trails showed nothing. These tests pin the fix.
"""
import sqlite3
from pathlib import Path

import pytest

import app.database as database
import app.organizer as organizer
from app.config import AppSettings

ROOT = Path(__file__).resolve().parent.parent
JS = (ROOT / "app/static/app.js").read_text(encoding="utf-8")
HTML = (ROOT / "app/static/index.html").read_text(encoding="utf-8")


@pytest.fixture()
def env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    monkeypatch.setattr(
        organizer, "reverse_geocode_offline", lambda lat, lon: ("United States", "Arizona")
    )
    import app.gpx_health as gpx_health

    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    return AppSettings(trails_dir=str(tmp_path / "trails"))


def _record(**over):
    rec = {
        "name": "T", "filename": "t.gpx", "file_path": "/x/t.gpx",
        "country": "USA", "state": "Arizona", "source": "osm", "source_id": "1",
        "source_url": None, "sha256": "abc", "distance_km": 1.0,
        "elevation_gain_m": 10, "elevation_loss_m": 9, "route_type": "Loop",
        "gpx_date": "", "min_lat": 33.4, "max_lat": 33.41, "min_lon": -111.9,
        "max_lon": -111.89, "center_lat": 33.405, "center_lon": -111.895,
        "start_lat": 33.4, "start_lon": -111.9, "end_lat": 33.41,
        "end_lon": -111.89, "point_count": 4,
        "geojson": '{"type":"LineString","coordinates":[[-111.9,33.4],[-111.89,33.41]]}',
    }
    rec.update(over)
    return rec


def test_insert_list_roundtrip(env):
    saved = database.insert_trail(
        _record(difficulty="Blue (Intermediate)", activities=["Ski / Snow"])
    )
    assert saved["difficulty"] == "Blue (Intermediate)"
    assert saved["activities"] == ["Ski / Snow"]
    listed = database.list_trails()
    assert listed[0]["difficulty"] == "Blue (Intermediate)"
    assert listed[0]["activities"] == ["Ski / Snow"]
    # Defaults stay blank/empty, activities always a list.
    saved2 = database.insert_trail(_record(file_path="/x/u.gpx", sha256="def", source_id="2"))
    assert saved2["difficulty"] == "" and saved2["activities"] == []


def test_migration_and_discovered_backfill(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    # Old-schema DB: trails without difficulty/activities.
    conn = sqlite3.connect(str(tmp_path / "library.db"))
    conn.execute(
        """CREATE TABLE trails (
            id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL,
            filename TEXT NOT NULL, file_path TEXT NOT NULL UNIQUE,
            country TEXT NOT NULL, state TEXT NOT NULL, source TEXT NOT NULL,
            source_id TEXT, source_url TEXT, sha256 TEXT NOT NULL UNIQUE,
            distance_km REAL NOT NULL DEFAULT 0,
            elevation_gain_m REAL NOT NULL DEFAULT 0,
            elevation_loss_m REAL NOT NULL DEFAULT 0,
            route_type TEXT NOT NULL DEFAULT 'One-Way',
            gpx_date TEXT NOT NULL DEFAULT '', user_rating INTEGER,
            notes TEXT NOT NULL DEFAULT '',
            min_lat REAL NOT NULL, max_lat REAL NOT NULL,
            min_lon REAL NOT NULL, max_lon REAL NOT NULL,
            center_lat REAL NOT NULL, center_lon REAL NOT NULL,
            start_lat REAL NOT NULL, start_lon REAL NOT NULL,
            end_lat REAL NOT NULL, end_lon REAL NOT NULL,
            point_count INTEGER NOT NULL DEFAULT 0,
            geojson TEXT NOT NULL, created_at TEXT NOT NULL)"""
    )
    conn.execute(
        "INSERT INTO trails (name,filename,file_path,country,state,source,source_id,"
        "sha256,min_lat,max_lat,min_lon,max_lon,center_lat,center_lon,start_lat,"
        "start_lon,end_lat,end_lon,geojson,created_at) VALUES "
        "('Old','o.gpx','/x/o.gpx','USA','Arizona','osm','42','sha42',"
        "33.4,33.41,-111.9,-111.89,33.405,-111.895,33.4,-111.9,33.41,-111.89,'{}','2026-01-01')"
    )
    conn.commit(); conn.close()

    database.init_db()  # migrate (no discovered row yet)
    trail = database.list_trails()[0]
    assert trail["difficulty"] == "" and trail["activities"] == []

    database.upsert_discovered_trails([{
        "cache_key": "osm::42", "source": "osm", "source_id": "42",
        "source_label": "OSM", "name": "Old", "country": "USA", "state": "Arizona",
        "region": "", "distance_km": 1.0, "route_type": "Loop",
        "difficulty": "Black Diamond", "surface": "",
        "activities": '["Ski / Snow"]', "description": "", "url": "",
        "min_lat": 33.4, "max_lat": 33.41, "min_lon": -111.9, "max_lon": -111.89,
        "start_lat": 33.4, "start_lon": -111.9, "geojson": "{}",
    }])
    database.init_db()  # backfill
    trail = database.list_trails()[0]
    assert trail["difficulty"] == "Black Diamond"
    assert trail["activities"] == ["Ski / Snow"]
    database.init_db()  # idempotent
    assert database.list_trails()[0]["difficulty"] == "Black Diamond"


def test_ingest_passes_difficulty(env, golden_gpx_bytes):
    res = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden.gpx", source="osm", source_id="7",
        settings=env, difficulty="Green (Easy)", activities=["Hiking"],
    )
    assert res.status == "imported"
    assert res.trail["difficulty"] == "Green (Easy)"
    assert res.trail["activities"] == ["Hiking"]


def test_duplicate_backfills_existing(env, golden_gpx_bytes):
    first = organizer.ingest_gpx_bytes(golden_gpx_bytes, "golden.gpx", settings=env)
    assert first.trail["difficulty"] == ""
    second = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden2.gpx", settings=env,
        difficulty="Blue (Intermediate)", activities='["Bike"]',
    )
    assert second.status == "duplicate_exact"
    assert second.duplicate_of["difficulty"] == "Blue (Intermediate)"
    assert second.duplicate_of["activities"] == ["Bike"]
    # Never overwrites a value already present.
    third = organizer.ingest_gpx_bytes(
        golden_gpx_bytes, "golden3.gpx", settings=env, difficulty="Black Diamond",
    )
    assert third.duplicate_of["difficulty"] == "Blue (Intermediate)"


def test_downloader_passes_cached_metadata():
    src = (ROOT / "app/downloader.py").read_text(encoding="utf-8")
    assert 'cached_meta.get("difficulty")' in src
    assert 'cached_meta.get("activities")' in src
    main = (ROOT / "app/main.py").read_text(encoding="utf-8")
    # Geojson props are slim (id/name/device); popup difficulty resolves
    # from the list payload, whose column set carries difficulty.
    assert 'column_set="geo"' in main
    db_src = (ROOT / "app/database.py").read_text(encoding="utf-8")
    assert "difficulty, activities, gpx_date" in db_src  # list column set
    assert 'difficulty=orig.get("difficulty")' in main  # editor copy inherits


def test_ui_badge_in_library_surfaces():
    assert "difficultyBadgeHtml(t.difficulty)" in JS  # My Trails row
    assert "difficultyBadgeHtml(props.difficulty)" in JS  # library popup
    assert "difficultyBadgeHtml(trail.difficulty)" in JS  # elevation drawer
    assert "onclick=" not in JS


def test_library_difficulty_filter_ui():
    # Chip row present with Unknown on by default, same tiers as Explore.
    assert 'id="library-diff-chips"' in HTML
    for tier in ("green", "blue", "black", "double", "unknown"):
        assert f'data-diff-tier="{tier}"' in HTML
    # Wired through the shared helpers/state machinery (no forked semantics).
    assert '_wireDifficultyChipBar("#library-diff-chips", libFilterState, _onLibraryChipsChanged)' in JS
    assert "_matchesDifficulty(libFilterState, t.difficulty)" in JS
    # Counts over the current (server-filtered) library set.
    assert '_updateDifficultyCounts("#library-diff-chips"' in JS
    # List AND map geometry follow the chips, client-side, no refetch.
    assert "_applyLibraryGeometry(getFilteredLibraryTrails())" in JS
    assert "_applyLibraryGeometry(state.trails)" not in JS
    # Persisted alongside other library chip filters; old state defaults.
    assert "filters: _serializeChipState(libFilterState)" in JS
    assert "_restoreChipState(libFilterState, saved.library.filters)" in JS
