"""Regression tests for the functional fix batch (2026-12-23 review).

Covers: dedup false positives, coordinate validation, delete resurrection,
watcher slow-copy/move semantics, distance/elevation/date/bounds
correctness, device identity matching, format fidelity, LIKE escaping,
and download-manager lifecycle. All offline; tmp dirs/monkeypatches only.
Expected distance/gain values are hand-derived, not snapshots.
"""
from __future__ import annotations

import asyncio
import json
import math
import threading
import time
from pathlib import Path

import gpxpy
import pytest
from fastapi.testclient import TestClient

import app.database as database
import app.organizer as organizer
from app.config import AppSettings
from app.gpx_utils import extract_elevation_profile, haversine_m, parse_gpx_bytes

TOKEN = "functional-batch-test-token"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


@pytest.fixture()
def ingest_env(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DB_PATH", tmp_path / "library.db")
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    database.init_db()
    monkeypatch.setattr(
        organizer, "reverse_geocode_offline", lambda lat, lon: ("United States", "Arizona")
    )
    import app.gpx_health as gpx_health

    monkeypatch.setattr(gpx_health.gpx_health_checker, "schedule_check", lambda **_kw: None)
    return AppSettings(trails_dir=str(tmp_path / "trails"))


def _gpx(name: str, points: list[tuple[float, float, float]]) -> bytes:
    seg = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele></trkpt>' for lat, lon, ele in points
    )
    return (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>{name}</name><trkseg>{seg}</trkseg></trk></gpx>"
    ).encode()


# ---------------------------------------------------------------- dedup ----

# West loop and east loop share trailhead (start=end) and near-identical
# length, but their interiors are ~1 km apart: distinct trails.
_WEST_LOOP = [
    (33.400, -111.900, 300.0), (33.404, -111.904, 320.0), (33.408, -111.904, 340.0),
    (33.408, -111.900, 320.0), (33.400, -111.900, 300.0),
]
_EAST_LOOP = [
    (33.400, -111.900, 300.0), (33.404, -111.896, 320.0), (33.408, -111.896, 340.0),
    (33.408, -111.900, 320.0), (33.400, -111.900, 300.0),
]


def test_dedup_same_endpoints_different_middle_imports(ingest_env):
    first = organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "west.gpx", settings=ingest_env)
    assert first.status == "imported"
    second = organizer.ingest_gpx_bytes(_gpx("East Loop", _EAST_LOOP), "east.gpx", settings=ingest_env)
    assert second.status == "imported", second.message


def test_dedup_short_trails_length_check_always_applies(ingest_env):
    # ~111 m vs ~222 m, same start/end area: previously length check was
    # skipped under 0.2 km and the longer trail was swallowed.
    short = [(33.4000, -111.900, 300.0), (33.4005, -111.900, 305.0), (33.4010, -111.900, 310.0)]
    longer = [(33.4000, -111.900, 300.0), (33.4010, -111.900, 305.0), (33.4020, -111.900, 310.0)]
    # Same start; ends 111 m apart (within 150 m endpoint tolerance).
    assert organizer.ingest_gpx_bytes(_gpx("Short", short), "s.gpx", settings=ingest_env).status == "imported"
    res = organizer.ingest_gpx_bytes(_gpx("Longer", longer), "l.gpx", settings=ingest_env)
    assert res.status == "imported", res.message


def test_dedup_loop_vs_out_and_back_imports(ingest_env):
    out_back = [
        (33.400, -111.900, 300.0), (33.404, -111.900, 320.0), (33.408, -111.900, 340.0),
        (33.404, -111.900, 320.0), (33.400, -111.900, 300.0),
    ]
    assert organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env).status == "imported"
    res = organizer.ingest_gpx_bytes(_gpx("Out Back", out_back), "o.gpx", settings=ingest_env)
    assert res.status == "imported", res.message


def test_dedup_true_duplicate_slightly_offset_still_detected(ingest_env):
    assert organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env).status == "imported"
    # Same route re-recorded ~11 m east, different name/bytes.
    offset = [(lat, lon + 0.00012, ele) for lat, lon, ele in _WEST_LOOP]
    res = organizer.ingest_gpx_bytes(_gpx("West Loop Again", offset), "w2.gpx", settings=ingest_env)
    assert res.status == "duplicate_spatial", res.message


# ------------------------------------------------------- coordinate checks ----

@pytest.mark.parametrize("lat,lon", [(999.0, -111.9), (-91.0, 0.5), (33.4, 181.0), (33.4, -999.0)])
def test_parse_rejects_out_of_range_coordinates(lat, lon):
    data = _gpx("Bad", [(33.400, -111.900, 300.0), (lat, lon, 310.0)])
    with pytest.raises(ValueError, match="(?i)coordinate|latitude|longitude"):
        parse_gpx_bytes(data)


def test_parse_rejects_null_island_point():
    data = _gpx("Bad", [(33.400, -111.900, 300.0), (0.0, 0.0, 0.0), (33.401, -111.900, 310.0)])
    with pytest.raises(ValueError, match="(?i)null island|0, 0|coordinate"):
        parse_gpx_bytes(data)


def test_parse_rejects_nan_coordinate():
    data = (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1"><trk><name>Bad</name>'
        '<trkseg><trkpt lat="33.4" lon="-111.9"/><trkpt lat="nan" lon="-111.9"/></trkseg></trk></gpx>'
    ).encode()
    with pytest.raises(ValueError):
        parse_gpx_bytes(data)


def test_ingest_invalid_coordinate_is_error_not_import(ingest_env):
    data = _gpx("Bad", [(33.400, -111.900, 300.0), (999.0, 998.0, 310.0)])
    res = organizer.ingest_gpx_bytes(data, "bad.gpx", settings=ingest_env)
    assert res.status == "error"
    assert database.list_trails() == []


# ------------------------------------------------------------- delete ----

def test_delete_failure_keeps_db_row_and_raises(ingest_env, tmp_path):
    res = organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env)
    trail = res.trail
    # Replace the file with a directory: unlink must fail.
    p = Path(trail["file_path"])
    p.unlink()
    p.mkdir()
    with pytest.raises(Exception):
        organizer.delete_trail(trail["id"], delete_file=True)
    assert database.get_trail_by_id(trail["id"]) is not None


def test_delete_removes_file_and_row_no_resurrection(ingest_env):
    res = organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env)
    p = Path(res.trail["file_path"])
    assert organizer.delete_trail(res.trail["id"], delete_file=True) is True
    assert not p.exists()
    assert database.get_trail_by_id(res.trail["id"]) is None
    counts = organizer.scan_library_folder(settings=ingest_env)
    assert counts["imported"] == 0


def test_delete_keep_file_leaves_file_explicitly(ingest_env):
    res = organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env)
    p = Path(res.trail["file_path"])
    assert organizer.delete_trail(res.trail["id"], delete_file=False) is True
    assert p.exists()
    assert database.get_trail_by_id(res.trail["id"]) is None


# ------------------------------------------------------------- watcher ----

def test_watcher_waits_for_slow_copy(tmp_path):
    from app.watcher import _wait_for_stable_file

    target = tmp_path / "slow.gpx"
    target.write_bytes(b"<gpx>")
    done = threading.Event()

    def writer():
        for _ in range(6):
            time.sleep(0.15)
            with target.open("ab") as fh:
                fh.write(b"x" * 100)
        done.set()

    t = threading.Thread(target=writer)
    t.start()
    assert _wait_for_stable_file(target, timeout=10.0, interval=0.1, stable_polls=2) is True
    assert done.is_set(), "returned before the writer finished"
    assert target.stat().st_size == 5 + 600
    t.join()


def _watcher_env(tmp_path, monkeypatch, ingest_result):
    import app.watcher as watcher

    settings = AppSettings(
        trails_dir=str(tmp_path / "trails"),
        watch_dir=str(tmp_path / "watch"),
        watch_enabled=True,
        watch_action="move",
    )
    (tmp_path / "watch").mkdir(exist_ok=True)
    monkeypatch.setattr(watcher, "load_settings", lambda: settings)
    monkeypatch.setattr(watcher, "ingest_gpx_bytes", lambda **kw: ingest_result)
    return watcher, settings


def test_watcher_move_keeps_duplicate_source_file(tmp_path, monkeypatch):
    from app.organizer import IngestResult

    watcher, _ = _watcher_env(
        tmp_path, monkeypatch,
        IngestResult(status="duplicate_exact", message="Exact duplicate of 'X'"),
    )
    src = tmp_path / "watch" / "dup.gpx"
    src.write_bytes(_gpx("West Loop", _WEST_LOOP))
    w = watcher.DownloadsWatcher()
    w._process_file(src, str(src))
    assert src.exists(), "move mode must not delete a duplicate's source file"
    assert "left" in w.get_status()["recent_events"][0]["message"].lower()


def test_watcher_move_removes_source_only_after_verified_import(tmp_path, monkeypatch):
    from app.organizer import IngestResult

    saved = tmp_path / "trails" / "West Loop.gpx"
    saved.parent.mkdir(parents=True)
    saved.write_bytes(_gpx("West Loop", _WEST_LOOP))
    watcher, _ = _watcher_env(
        tmp_path, monkeypatch,
        IngestResult(status="imported", message="Saved", trail={"file_path": str(saved)}),
    )
    src = tmp_path / "watch" / "west.gpx"
    src.write_bytes(_gpx("West Loop", _WEST_LOOP))
    w = watcher.DownloadsWatcher()
    w._process_file(src, str(src))
    assert not src.exists()


# ------------------------------------------- distance / elevation / dates ----

def test_distance_is_2d_not_3d_on_steep_trail():
    # 10 steps of 100 m horizontal (0.00089932 deg lat ~ 100 m) + 100 m up.
    # Hand-derived: 2D distance ~1.00 km; old length_3d gave ~1.42 km.
    step_deg = 100.0 / 111194.9
    points = [(33.400 + i * step_deg, -111.900, 300.0 + i * 100.0) for i in range(11)]
    parsed = parse_gpx_bytes(_gpx("Steep", points))
    expected_km = sum(
        haversine_m(points[i - 1][0], points[i - 1][1], points[i][0], points[i][1])
        for i in range(1, len(points))
    ) / 1000.0
    assert expected_km == pytest.approx(1.0, abs=0.01)
    assert parsed.distance_km == pytest.approx(expected_km, abs=0.01)


def test_profile_gain_agrees_with_db_gain():
    # Noisy elevations: raw diff-sum and smoothed gain used to disagree.
    eles = [300.0, 305.0, 300.0, 306.0, 301.0, 308.0, 303.0, 310.0]
    points = [(33.400 + i * 0.001, -111.900, ele) for i, ele in enumerate(eles)]
    data = _gpx("Noisy", points)
    parsed = parse_gpx_bytes(data)
    profile = extract_elevation_profile(data)
    assert profile["elevation_gain_m"] == pytest.approx(parsed.elevation_gain_m, abs=0.1)
    assert profile["elevation_loss_m"] == pytest.approx(parsed.elevation_loss_m, abs=0.1)


def test_gpx_date_uses_utc_date():
    data = (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        "<metadata><time>2026-01-01T01:00:00+09:00</time></metadata>"
        "<trk><name>Dated</name><trkseg>"
        '<trkpt lat="33.4" lon="-111.9"><ele>300</ele></trkpt>'
        '<trkpt lat="33.401" lon="-111.9"><ele>310</ele></trkpt>'
        "</trkseg></trk></gpx>"
    ).encode()
    # 2026-01-01 01:00 +09:00 == 2025-12-31 16:00 UTC.
    assert parse_gpx_bytes(data).gpx_date == "2025-12-31"


def test_antimeridian_bounds_wrap():
    points = [(65.0, 179.9, 100.0), (65.001, -179.9, 110.0), (65.002, -179.8, 120.0)]
    parsed = parse_gpx_bytes(_gpx("Dateline", points))
    # Minimal arc crossing the antimeridian: west edge > east edge.
    assert parsed.min_lon == pytest.approx(179.9)
    assert parsed.max_lon == pytest.approx(-179.8)
    assert abs(parsed.center_lon) > 179.0


def test_antimeridian_trail_found_by_bbox_query(ingest_env):
    points = [(65.0, 179.9, 100.0), (65.001, -179.9, 110.0)]
    res = organizer.ingest_gpx_bytes(_gpx("Dateline", points), "d.gpx", settings=ingest_env)
    assert res.status == "imported"
    found = database.list_trails_in_bbox(64.0, 66.0, 179.0, -179.0)
    assert [t["name"] for t in found] == ["Dateline"]
    found_east = database.list_trails_in_bbox(64.0, 66.0, -180.0, -179.5)
    assert [t["name"] for t in found_east] == ["Dateline"]


# ------------------------------------------------------- device identity ----

def test_device_identity_key_uses_geometry_not_name():
    from app.main import _trail_identity_key

    a = _trail_identity_key(33.4, -111.9, 33.408, -111.9, 1.85)
    b = _trail_identity_key(33.40001, -111.90001, 33.40801, -111.90001, 1.85)
    c = _trail_identity_key(34.4, -111.9, 34.408, -111.9, 1.85)
    assert a == b  # ~1 m jitter rounds to the same identity
    assert a != c


# ------------------------------------------------------------- formats ----

_ROUTE_GPX = (
    '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
    "<metadata><name>With Route</name></metadata>"
    "<wpt lat=\"33.405\" lon=\"-111.905\"><ele>500</ele><name>Summit</name></wpt>"
    "<rte><name>Planned Route</name>"
    '<rtept lat="33.400" lon="-111.900"><ele>300</ele></rtept>'
    '<rtept lat="33.404" lon="-111.902"><ele>350</ele></rtept>'
    '<rtept lat="33.408" lon="-111.900"><ele>400</ele></rtept></rte>'
    "<trk><name>Recorded</name><trkseg>"
    '<trkpt lat="33.400" lon="-111.900"><ele>300</ele><time>2026-06-01T15:00:00Z</time></trkpt>'
    '<trkpt lat="33.401" lon="-111.900"><ele>310</ele><time>2026-06-01T15:01:00Z</time></trkpt>'
    '<trkpt lat="33.402" lon="-111.899"><ele>320</ele><time>2026-06-01T15:02:00Z</time></trkpt>'
    "</trkseg></trk></gpx>"
).encode()


def test_kml_export_preserves_route_timestamps_waypoint():
    from app.formats import convert_any_to_gpx, export_gpx_as_kml

    kml = export_gpx_as_kml(_ROUTE_GPX, "With Route")
    back, _ = convert_any_to_gpx(kml, "with_route.kml")
    gpx = gpxpy.parse(back.decode())
    assert len(gpx.routes) == 1
    assert len(gpx.routes[0].points) == 3
    times = [p.time for seg in gpx.tracks[0].segments for p in seg.points]
    assert times[0] is not None and times[0].hour == 15
    assert gpx.waypoints and gpx.waypoints[0].elevation == 500.0


def test_geojson_export_preserves_route_timestamps_waypoint_ele():
    from app.formats import convert_any_to_gpx, export_gpx_as_geojson

    gj = export_gpx_as_geojson(_ROUTE_GPX, "With Route")
    obj = json.loads(gj)
    kinds = [f["properties"].get("kind") for f in obj["features"]]
    assert "route" in kinds
    back, _ = convert_any_to_gpx(gj, "with_route.geojson")
    gpx = gpxpy.parse(back.decode())
    assert len(gpx.routes) == 1 and len(gpx.routes[0].points) == 3
    times = [p.time for seg in gpx.tracks[0].segments for p in seg.points]
    assert times[0] is not None and times[0].hour == 15
    assert gpx.waypoints and gpx.waypoints[0].elevation == 500.0


def test_tcx_import_preserves_time_and_heart_rate():
    from app.formats import convert_any_to_gpx

    tcx = (
        '<?xml version="1.0"?><TrainingCenterDatabase '
        'xmlns="http://www.garmin.com/xmlschemas/TrainingCenterDatabase/v2">'
        "<Activities><Activity><Id>2026-06-01T15:00:00Z</Id><Lap><Track>"
        "<Trackpoint><Time>2026-06-01T15:00:00Z</Time><Position>"
        "<LatitudeDegrees>33.4</LatitudeDegrees><LongitudeDegrees>-111.9</LongitudeDegrees>"
        "</Position><AltitudeMeters>300</AltitudeMeters>"
        "<HeartRateBpm><Value>120</Value></HeartRateBpm></Trackpoint>"
        "<Trackpoint><Time>2026-06-01T15:01:00Z</Time><Position>"
        "<LatitudeDegrees>33.401</LatitudeDegrees><LongitudeDegrees>-111.9</LongitudeDegrees>"
        "</Position><AltitudeMeters>310</AltitudeMeters>"
        "<HeartRateBpm><Value>130</Value></HeartRateBpm></Trackpoint>"
        "</Track></Lap></Activity></Activities></TrainingCenterDatabase>"
    ).encode()
    gpx_bytes, _ = convert_any_to_gpx(tcx, "activity.tcx")
    gpx = gpxpy.parse(gpx_bytes.decode())
    pts = gpx.tracks[0].segments[0].points
    assert pts[0].time is not None and pts[0].time.hour == 15
    assert b"120" in gpx_bytes  # heart rate preserved in extensions


def test_kml_gx_track_import_preserves_timestamps():
    from app.formats import convert_any_to_gpx

    kml = (
        '<?xml version="1.0"?><kml xmlns="http://www.opengis.net/kml/2.2" '
        'xmlns:gx="http://www.google.com/kml/ext/2.2"><Document><name>Gx</name>'
        "<Placemark><name>Gx</name><gx:Track>"
        "<when>2026-06-01T15:00:00Z</when><gx:coord>-111.9 33.4 300</gx:coord>"
        "<when>2026-06-01T15:01:00Z</when><gx:coord>-111.9 33.401 310</gx:coord>"
        "</gx:Track></Placemark></Document></kml>"
    ).encode()
    gpx_bytes, _ = convert_any_to_gpx(kml, "gx.kml")
    gpx = gpxpy.parse(gpx_bytes.decode())
    pts = gpx.tracks[0].segments[0].points
    assert pts[0].time is not None and pts[0].time.hour == 15


# ---------------------------------------------------------------- LIKE ----

def test_search_like_wildcards_are_literal(ingest_env):
    organizer.ingest_gpx_bytes(_gpx("100% Fun Trail", _WEST_LOOP), "a.gpx", settings=ingest_env)
    organizer.ingest_gpx_bytes(_gpx("Plain Trail", _EAST_LOOP), "b.gpx", settings=ingest_env)
    assert [t["name"] for t in database.list_trails(q="%")] == ["100% Fun Trail"]
    assert [t["name"] for t in database.list_trails(q="100%")] == ["100% Fun Trail"]
    assert database.list_trails(q="_lain") == []


# ------------------------------------------------------------ downloader ----

def test_download_resume_from_sync_context_after_worker_exit(monkeypatch):
    """Resume called with no running loop (sync endpoint) must not raise."""
    import app.downloader as downloader

    manager = downloader.PoliteDownloadManager()
    manager.items.append(
        downloader.QueueItem(source="test", source_id="1", name="T", status="pending")
    )
    manager.paused = True
    # No running event loop in this thread: old code raised RuntimeError.
    status = manager.resume()
    assert status["paused"] is False


def test_download_cancel_during_download_skips_ingest(monkeypatch):
    import app.downloader as downloader

    ingested = []
    started = threading.Event()
    release = threading.Event()

    class FakeAdapter:
        async def download_gpx(self, source_id, fallback_name=""):
            started.set()
            await asyncio.to_thread(release.wait, 5)
            return _gpx("West Loop", _WEST_LOOP), "west.gpx"

    monkeypatch.setattr(downloader, "get_source", lambda source: FakeAdapter())
    monkeypatch.setattr(
        downloader, "ingest_gpx_bytes",
        lambda *a, **kw: ingested.append(a) or (_ for _ in ()).throw(AssertionError("ingested")),
    )
    monkeypatch.setattr(downloader, "load_settings", lambda: AppSettings())

    async def scenario():
        manager = downloader.PoliteDownloadManager()
        await manager.enqueue([{"source": "test", "source_id": "1", "name": "West"}])
        await asyncio.to_thread(started.wait, 5)
        manager.cancel()
        release.set()
        await manager._task
        return manager

    manager = asyncio.run(scenario())
    assert ingested == []
    assert manager.items[0].status == "cancelled"


def test_download_enqueue_during_shutdown_not_stranded(monkeypatch):
    import app.downloader as downloader

    class FakeAdapter:
        async def download_gpx(self, source_id, fallback_name=""):
            return _gpx("West Loop", _WEST_LOOP), "west.gpx"

    from app.organizer import IngestResult

    monkeypatch.setattr(downloader, "get_source", lambda source: FakeAdapter())
    monkeypatch.setattr(
        downloader, "ingest_gpx_bytes",
        lambda *a, **kw: IngestResult(status="imported", message="ok", trail={"id": 1, "country": "US", "state": "AZ"}),
    )
    settings = AppSettings(polite_min_delay=0.5, polite_max_delay=1.0)
    settings.polite_min_delay = 0.0
    settings.polite_max_delay = 0.0
    monkeypatch.setattr(downloader, "load_settings", lambda: settings)

    async def scenario():
        manager = downloader.PoliteDownloadManager()
        await manager.enqueue([{"source": "test", "source_id": "1", "name": "One"}])
        await manager._task
        # Worker has exited; a fresh enqueue must start a new worker.
        await manager.enqueue([{"source": "test", "source_id": "2", "name": "Two"}])
        await manager._task
        return manager

    manager = asyncio.run(scenario())
    assert [it.status for it in manager.items] == ["imported", "imported"]


# ------------------------------------------------------------- save-edit ----

@pytest.fixture()
def client(monkeypatch):
    monkeypatch.setenv("FINDTRAILS_API_TOKEN", TOKEN)
    from app.main import app

    return TestClient(app, base_url="http://127.0.0.1:8765", raise_server_exceptions=False)


def test_save_edit_rejects_out_of_range_and_oversized(client, monkeypatch, ingest_env):
    from app import main

    monkeypatch.setattr(main, "load_settings", lambda: ingest_env)
    res = organizer.ingest_gpx_bytes(_gpx("West Loop", _WEST_LOOP), "w.gpx", settings=ingest_env)
    trail_id = res.trail["id"]

    bad = client.post(
        f"/api/trails/{trail_id}/save-edit",
        headers=AUTH,
        json={
            "new_name": "Bad Edit",
            "segments": [[{"lat": 999.0, "lon": 998.0}, {"lat": 33.4, "lon": -111.9}]],
        },
    )
    assert bad.status_code in (400, 422)

    huge = client.post(
        f"/api/trails/{trail_id}/save-edit",
        headers=AUTH,
        json={
            "new_name": "Huge Edit",
            "segments": [[{"lat": 33.4 + i * 1e-6, "lon": -111.9} for i in range(200_001)]],
        },
    )
    assert huge.status_code in (400, 413, 422)


def test_editable_discloses_downsampling_and_preserves_time(client, monkeypatch, ingest_env):
    from app import main

    monkeypatch.setattr(main, "load_settings", lambda: ingest_env)
    points = [(33.400 + i * 0.0001, -111.900, 300.0 + i) for i in range(300)]
    seg = "".join(
        f'<trkpt lat="{lat}" lon="{lon}"><ele>{ele}</ele>'
        f"<time>2026-06-01T15:{i // 60:02d}:{i % 60:02d}Z</time></trkpt>"
        for i, (lat, lon, ele) in enumerate(points)
    )
    data = (
        '<gpx version="1.1" xmlns="http://www.topografix.com/GPX/1/1">'
        f"<trk><name>Long</name><trkseg>{seg}</trkseg></trk></gpx>"
    ).encode()
    res = organizer.ingest_gpx_bytes(data, "long.gpx", settings=ingest_env)
    editable = client.get(f"/api/trails/{res.trail['id']}/editable", headers=AUTH)
    assert editable.status_code == 200
    body = editable.json()
    assert body["downsampled"] is True
    assert body["original_point_count"] == 300
    assert body["segments"][0][0]["time"].startswith("2026-06-01T15:00:00")
