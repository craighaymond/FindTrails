"""Regression tests for all P1 audit fixes (data integrity, stability, performance)."""

from __future__ import annotations

import asyncio
import json
import sqlite3
import time
from pathlib import Path
from unittest.mock import patch

from fastapi.testclient import TestClient

SAMPLE_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test">
  <trk><name>Trail A</name><trkseg>
    <trkpt lat="33.450" lon="-111.480"></trkpt>
    <trkpt lat="33.455" lon="-111.475"></trkpt>
    <trkpt lat="33.460" lon="-111.470"></trkpt>
  </trkseg></trk>
</gpx>
"""

TWO_SEG_GPX = b"""<?xml version="1.0" encoding="UTF-8"?>
<gpx version="1.1" creator="test">
  <trk><name>Two Segs</name>
    <trkseg>
      <trkpt lat="33.450" lon="-111.480"></trkpt>
      <trkpt lat="33.451" lon="-111.479"></trkpt>
      <trkpt lat="33.452" lon="-111.478"></trkpt>
    </trkseg>
    <trkseg>
      <trkpt lat="34.000" lon="-112.000"></trkpt>
      <trkpt lat="34.001" lon="-112.001"></trkpt>
      <trkpt lat="34.002" lon="-112.002"></trkpt>
    </trkseg>
  </trk>
</gpx>
"""


def test_center_distance_sql_preserves_fractional_degrees_and_antimeridian():
    from app.database import _center_order_clause

    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE pts (name TEXT, lat REAL, lon REAL)")
    conn.executemany(
        "INSERT INTO pts VALUES (?, ?, ?)",
        [
            ("near", 33.0, -111.10),
            ("far", 33.0, -111.75),
            ("mid", 33.0, -111.40),
        ],
    )
    expr, params = _center_order_clause((33.0, -111.0), "lat", "lon")
    rows = [r[0] for r in conn.execute(f"SELECT name FROM pts ORDER BY {expr}", params).fetchall()]
    assert rows == ["near", "mid", "far"]

    # Antimeridian wrap: -179.9 is 0.2 deg from +179.9, closer than +178.5 (1.4 deg)
    conn.execute("DELETE FROM pts")
    conn.executemany(
        "INSERT INTO pts VALUES (?, ?, ?)",
        [
            ("across_line", 10.0, -179.9),
            ("same_side_far", 10.0, 178.5),
        ],
    )
    expr2, params2 = _center_order_clause((10.0, 179.9), "lat", "lon")
    rows2 = [r[0] for r in conn.execute(f"SELECT name FROM pts ORDER BY {expr2}", params2).fetchall()]
    assert rows2 == ["across_line", "same_side_far"]
    conn.close()


def test_tile_cache_closes_sqlite_connections_and_clears_recent(tmp_path: Path):
    import httpx
    from app.tile_cache import TILE_SOURCES, TileCache

    tc = TileCache(tmp_path / "tiles")
    png = b"\x89PNG\r\n\x1a\n" + b"\x00" * 32
    tc._store(TILE_SOURCES["osm"], 1, 0, 0, png, "image/png", "png", httpx.Headers(), time.time())
    assert tc._lookup("osm", 1, 0, 0) is not None
    tc._touch("osm", 1, 0, 0, 0.0)
    assert ("osm", 1, 0, 0) in tc._recent

    before = tc.clear()
    assert before["tiles"] == 1
    assert tc._recent == {}
    # On Windows, unlinking index.db fails with PermissionError if any sqlite3 connection leaked!
    db_file = tc.root / "index.db"
    if db_file.exists():
        db_file.unlink()
    assert not db_file.exists()


def test_explore_plan_world_bounds_fast_and_antimeridian_preserved():
    from app.explore import MAX_PLAN_TILES, _build_cache_record, get_cached_explore_bbox, plan_explore_tiles

    t0 = time.monotonic()
    with patch("app.explore.get_fresh_scanned_tiles", return_value=set()):
        plan = plan_explore_tiles(-89.0, 89.0, -180.0, 180.0)
    elapsed = time.monotonic() - t0
    assert elapsed < 1.0, f"plan_explore_tiles too slow: {elapsed:.2f}s"
    assert plan["total_tiles"] <= MAX_PLAN_TILES

    # Antimeridian-crossing trail bounds should have min_lon > max_lon (shortest wrap), not [-179.9, 179.9]
    rec = _build_cache_record(
        source="osm",
        source_id="1",
        source_label="OSM",
        name="Fiji Cross",
        segments=[[( -16.5, 179.9), (-16.5, -179.9)]],
        country="Fiji",
        state="",
        region="",
    )
    assert rec is not None
    assert rec["min_lon"] > rec["max_lon"]

    # get_cached_explore_bbox must not collapse west > east into east = west + 0.01
    seen_bboxes = []

    def fake_build(s, n, w, e, zoom=None):
        seen_bboxes.append((s, n, w, e))
        return {"count": 0, "total": 0, "geojson": {"type": "FeatureCollection", "features": []}}

    with (
        patch("app.explore.explore_data_fingerprint", return_value=""),
        patch("app.explore._build_cached_bundle", side_effect=fake_build),
    ):
        get_cached_explore_bbox(-17.0, -16.0, 179.5, -179.5, zoom=10)
    assert seen_bboxes == [(-17.0, -16.0, 179.5, -179.5)]


def test_xml_entity_expansion_blocked():
    from app.devices import _gpx_identity_from_bytes
    from app.explore import _parse_norway_xml
    from app.formats import _kml_bytes_to_gpx, _tcx_bytes_to_gpx
    from app.gpx_utils import parse_gpx_bytes

    bomb = b'<?xml version="1.0"?><!DOCTYPE foo [<!ENTITY xxe "boom">]><gpx>&xxe;</gpx>'
    for fn in (
        parse_gpx_bytes,
        lambda b: _kml_bytes_to_gpx(b, "a.kml"),
        lambda b: _tcx_bytes_to_gpx(b, "a.tcx"),
        _gpx_identity_from_bytes,
        lambda b: _parse_norway_xml(b.decode("utf-8"), "Norway", ""),
    ):
        try:
            fn(bomb)
            raise AssertionError(f"{fn} did not reject XML entity bomb")
        except ValueError:
            pass


def test_elevation_handles_none_and_does_not_bridge_segments():
    from app.elevation import enrich_gpx_elevation

    class FakeResp:
        def __init__(self, status_code, payload):
            self.status_code = status_code
            self._payload = payload

        def json(self):
            return self._payload

    class FakeClient:
        def __init__(self, payload):
            self._payload = payload

        def get(self, *a, **kw):
            return FakeResp(200, self._payload)

    # All-None elevations -> returns unchanged without crashing
    with patch("app.elevation.get_sync_client", return_value=FakeClient({"elevation": [None, None, None]})):
        out, enriched = enrich_gpx_elevation(SAMPLE_GPX)
    assert enriched is False
    assert out == SAMPLE_GPX

    # Partial None + NaN across two segments: seg 1 gets [100, 150, 200], seg 2 has all None -> stays None (no cross-seg bleed!)
    with patch(
        "app.elevation.get_sync_client",
        return_value=FakeClient({"elevation": [100.0, None, 200.0, None, float("nan"), None]}),
    ):
        out2, enriched2 = enrich_gpx_elevation(TWO_SEG_GPX)
    assert enriched2 is True
    import gpxpy

    g = gpxpy.parse(out2.decode("utf-8"))
    s0 = [p.elevation for p in g.tracks[0].segments[0].points]
    s1 = [p.elevation for p in g.tracks[0].segments[1].points]
    assert s0 == [100.0, 150.0, 200.0]
    assert s1 == [None, None, None]


def test_strava_refresh_serialized_with_lock():
    from app.config import AppSettings
    from app import strava

    calls = 0

    class FakeResp:
        def raise_for_status(self):
            pass

        def json(self):
            return {
                "access_token": "new-tok",
                "refresh_token": "new-ref",
                "expires_at": int(time.time()) + 3600,
            }

    class FakeAsyncClient:
        async def post(self, *a, **kw):
            nonlocal calls
            calls += 1
            await asyncio.sleep(0.05)
            return FakeResp()

    s = AppSettings(
        strava_client_id="1",
        strava_client_secret="sec",
        strava_refresh_token="old-ref",
        strava_access_token="old-tok",
        strava_token_expires_at=0,
    )
    saved_state = {"s": s.model_copy(deep=True)}

    def fake_load():
        return saved_state["s"].model_copy(deep=True)

    def fake_save(cfg):
        saved_state["s"] = cfg.model_copy(deep=True)
        return cfg

    async def run():
        with (
            patch.object(strava, "get_async_client", return_value=FakeAsyncClient()),
            patch.object(strava, "load_settings", side_effect=fake_load),
            patch.object(strava, "save_settings", side_effect=fake_save),
        ):
            r1, r2, r3 = await asyncio.gather(
                strava.ensure_valid_strava_token(s.model_copy(deep=True)),
                strava.ensure_valid_strava_token(s.model_copy(deep=True)),
                strava.ensure_valid_strava_token(s.model_copy(deep=True)),
            )
            return r1, r2, r3

    assert asyncio.run(run()) == ("new-tok", "new-tok", "new-tok")
    assert calls == 1


def test_api_p1_fixes_unicode_download_geojson_cap_and_ui_state(tmp_path: Path):
    import os
    from app import main

    token = "test-p1-token"
    headers = {"X-FindTrails-Token": token, "Origin": "http://127.0.0.1:8765"}
    client = TestClient(main.app, base_url="http://127.0.0.1:8765")

    # 1. Unicode filename in KML/GeoJSON download does not raise UnicodeEncodeError
    gpx_file = tmp_path / 'Montanas_Sol.gpx'
    gpx_file.write_bytes(SAMPLE_GPX)
    trail_row = {
        "id": 42,
        "name": 'Montañas "Sol"',
        "filename": 'Montañas "Sol".gpx',
        "file_path": str(gpx_file),
    }
    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch.object(main, "get_trail_by_id", return_value=trail_row),
    ):
        resp = client.get("/api/trails/42/download?fmt=kml", headers=headers)
        assert resp.status_code == 200, resp.text
        cd = resp.headers["content-disposition"]
        assert "filename*=UTF-8''" in cd
        assert "Monta%C3%B1as" in cd

    # 2. Unscoped /api/trails/geojson applies LIBRARY_GEO_UNSCOPED_MAX_ZOOM when zoom is omitted
    seen_zooms = []
    orig_tol = main.tolerance_for_zoom

    def spy_tol(z):
        seen_zooms.append(z)
        return orig_tol(z)

    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch.object(main, "get_library_summary", return_value={"library_fingerprint": "fp-p1-test"}),
        patch.object(main, "count_trails", return_value=0),
        patch.object(main, "list_trails", return_value=[]),
        patch.object(main, "tolerance_for_zoom", side_effect=spy_tol),
    ):
        main._GEOJSON_RESPONSE_CACHE.clear()
        resp = client.get("/api/trails/geojson", headers=headers)
        assert resp.status_code == 200
        assert seen_zooms == [main.LIBRARY_GEO_UNSCOPED_MAX_ZOOM]

    # 3. api_save_ui_state writes atomically using unique temp file
    ui_file = tmp_path / "ui_state.json"
    with (
        patch.dict(os.environ, {"FINDTRAILS_API_TOKEN": token}),
        patch.object(main, "DATA_DIR", tmp_path),
        patch.object(main, "UI_STATE_FILE", ui_file),
    ):
        resp = client.post("/api/ui-state", headers=headers, json={"activeTab": "explore"})
        assert resp.status_code == 200
        assert json.loads(ui_file.read_text(encoding="utf-8")) == {"activeTab": "explore"}


def test_linux_device_scan_no_unbounded_rglob_and_sync_plan_skips_strava_activities():
    dev_src = (Path(__file__).resolve().parent.parent / "app" / "devices.py").read_text(encoding="utf-8")
    assert "base.rglob(" not in dev_src

    main_src = (Path(__file__).resolve().parent.parent / "app" / "main.py").read_text(encoding="utf-8")
    assert 'src_id.startswith("activit")' in main_src


def test_watcher_move_mode_never_deletes_on_empty_saved_path(tmp_path: Path):
    from app import watcher
    from app.config import AppSettings
    from app.organizer import IngestResult

    src_dir = tmp_path / "downloads"
    lib_dir = tmp_path / "trails"
    src_dir.mkdir()
    lib_dir.mkdir()
    src_file = src_dir / "hike.gpx"
    src_file.write_bytes(SAMPLE_GPX)

    w = watcher.DownloadsWatcher()
    fake_res = IngestResult(status="imported", message="ok", trail={"file_path": ""})
    cfg = AppSettings(trails_dir=str(lib_dir), watch_dir=str(src_dir), watch_action="move")
    with (
        patch.object(watcher, "_wait_for_stable_file", return_value=True),
        patch.object(watcher, "load_settings", return_value=cfg),
        patch.object(watcher, "ingest_gpx_bytes", return_value=fake_res),
    ):
        w._process_file(src_file, str(src_file))
    # Source file must remain untouched when trail.file_path is empty!
    assert src_file.exists()


def test_settings_corrupt_backup_and_atomic_save(tmp_path: Path):
    from app import config

    s_file = tmp_path / "settings.json"
    trails_dir = tmp_path / "trails"
    s_file.write_text("{corrupt-json", encoding="utf-8")
    with (
        patch.object(config, "DATA_DIR", tmp_path),
        patch.object(config, "SETTINGS_FILE", s_file),
        patch.object(config, "DEFAULT_TRAILS_DIR", trails_dir),
    ):
        loaded = config.load_settings()
        assert loaded.trails_dir == str(trails_dir)
        assert (tmp_path / "settings.json.corrupt").exists()
        saved = config.save_settings(config.AppSettings(trails_dir=str(trails_dir), google_api_key="k123"))
        assert saved.google_api_key == "k123"
        assert json.loads(s_file.read_text(encoding="utf-8"))["google_api_key"] == "k123"


def test_scan_library_folder_updates_modified_file_and_fingerprint_tracks_rating(tmp_path: Path):
    from app import database, organizer
    from app.config import AppSettings

    db_file = tmp_path / "library.db"
    trails_dir = tmp_path / "trails"
    trails_dir.mkdir()
    gpx_path = trails_dir / "mesa.gpx"
    gpx_path.write_bytes(SAMPLE_GPX)

    with (
        patch.object(database, "DATA_DIR", tmp_path),
        patch.object(database, "DB_PATH", db_file),
        patch.object(organizer, "reverse_geocode_offline", return_value=("United States", "Arizona")),
    ):
        database.init_db()
        cfg = AppSettings(trails_dir=str(trails_dir))
        c1 = organizer.scan_library_folder(cfg)
        assert c1["imported"] == 1 and c1["error"] == 0

        # Fingerprint changes when user_rating is updated
        fp1 = database.get_library_summary()["library_fingerprint"]
        trails = database.list_trails(include_geojson=False)
        database.update_trail_meta(trails[0]["id"], user_rating=5)
        fp2 = database.get_library_summary()["library_fingerprint"]
        assert fp1 != fp2

        # Modify file on disk -> rescan updates existing row instead of UNIQUE error
        gpx_path.write_bytes(SAMPLE_GPX.replace(b"Trail A", b"Trail A Modified"))
        c2 = organizer.scan_library_folder(cfg)
        assert c2["imported"] == 1 and c2["error"] == 0
        trails_after = database.list_trails(include_geojson=False)
        assert len(trails_after) == 1
        assert trails_after[0]["name"] == "Trail A Modified"
